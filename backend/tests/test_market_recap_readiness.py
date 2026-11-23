"""复盘就绪门 + 归档/列表接口的测试。

核心诉求(用户 2026-11-23): "必须是采集当日数据后的复盘, 以参与计算的数据时间为准,
定时任务启动可能要后移、等数据落盘并完成数据检查后再复盘"。
这里验证三件事:
  1. 非交易日直接跳过, 连数据都没碰;
  2. 数据没就绪就一直等, 到 22:00 放弃并推 error, **不归档**;
  3. 归档记录带上 kind / baseline_as_of / data_dates, 历史复盘能看出数据日期。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.jobs import daily_pipeline as dp


class _Repo:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)


def _app_state(events: list):
    class _QS:
        def push_review_event(self, payload):
            events.append(json.loads(payload))
    return SimpleNamespace(quote_service=_QS(), depth_service=None)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """装好最小环境: AI key 有、交易日=是、core_ready 由测试控制。"""
    from app import secrets_store as ss
    from app.services import market_recap_reports, pipeline_state, trading_calendar

    monkeypatch.setattr(ss, "get_ai_key", lambda: "test-key")
    monkeypatch.setattr(trading_calendar, "is_trading_day", lambda d: True)
    monkeypatch.setattr(
        market_recap_reports, "save_report",
        lambda r: (_saved.append(r) or r),
    )
    _saved: list[dict] = []
    events: list[dict] = []
    monkeypatch.setattr(dp, "_get_app_state", lambda: _app_state(events))
    return SimpleNamespace(tmp=tmp_path, saved=_saved, events=events,
                           pipeline_state=pipeline_state, monkeypatch=monkeypatch)


def test_skips_when_not_trading_day(env):
    from app.services import trading_calendar

    called = {"n": 0}
    env.monkeypatch.setattr(trading_calendar, "is_trading_day", lambda d: False)
    env.monkeypatch.setattr(dp, "_wait_core_ready",
                            lambda *a: called.__setitem__("n", called["n"] + 1) or True)
    import asyncio
    asyncio.run(dp._run_scheduled_review(_Repo(env.tmp)))
    assert called["n"] == 0          # 非交易日连就绪门都不该进
    assert env.saved == []


def test_aborts_without_archiving_when_data_not_ready(env):
    import asyncio

    env.monkeypatch.setattr(dp, "_wait_core_ready", lambda *a: _async_false())
    env.monkeypatch.setattr(dp, "_stream_review_with_retry",
                            lambda *a, **k: pytest.fail("数据没就绪就不该调用 LLM"))
    asyncio.run(dp._run_scheduled_review(_Repo(env.tmp)))
    assert env.saved == []
    assert env.events and env.events[-1]["type"] == "error"
    assert "未在" in env.events[-1]["message"]


async def _async_false() -> bool:
    return False


def test_archives_with_kind_and_data_dates(env):
    import asyncio

    env.monkeypatch.setattr(dp, "_wait_core_ready", lambda *a: _async_true())

    async def _fake_stream(repo, qs, ds, as_of=None, s10=None):
        return "报告正文", {
            "as_of": as_of.isoformat() if as_of else None,
            "emotion_score": 31, "emotion_label": "偏冷",
            "emotion_data_date": as_of.isoformat() if as_of else None,
            "summary": "摘要",
            "materials": {"news_latest": "2026-11-18", "holdings_date": "2026-11-20",
                          "s10_nav_date": "2026-11-20"},
        }

    env.monkeypatch.setattr(dp, "_stream_review_with_retry", _fake_stream)
    asyncio.run(dp._run_scheduled_review(_Repo(env.tmp)))
    assert len(env.saved) == 1
    rec = env.saved[0]
    assert rec["kind"] == "day"
    assert rec["baseline_as_of"]
    assert rec["content"] == "报告正文"
    # 新闻日期与基准日不同 → 必须原样落盘, 不能被"当天化"
    assert rec["data_dates"]["news"] == "2026-11-18"
    assert rec["data_dates"]["holdings"] == "2026-11-20"
    assert rec["sections"] == {"strategy": []}


async def _async_true() -> bool:
    return True


def test_review_job_misfire_grace_is_tight():
    """复盘必须等数据就绪, 不存在"迟到还能补"——2 小时宽限只会凭空补跑昨天的复盘。"""
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler()
    dp._register_review_job(sched, _Repo(Path(".")), 15, 40)
    job = sched.get_job(dp.REVIEW_JOB_ID)
    assert job.misfire_grace_time == 600

