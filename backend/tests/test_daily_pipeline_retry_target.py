"""盘后重试「补跑哪一天」—— 防止凌晨空转整夜 (2026-11-04/05 实测)。

事故形态: 重试 job 从 20:00 跑到次日 07:00, 但 00:00 之后 `cn_today()` 已经是
新的一天, 那天根本还没有收盘数据 → 每次都以 0 行 / 覆盖率 0.0% 判定"未就绪",
于是整个凌晨每轮都真跑一遍完整管道 (00:00 → 01:45 跑完), 把前一天刚补好的
ETF 分区又重写一遍。
"""

from __future__ import annotations

import inspect
from datetime import date

import pytest

from app.jobs import daily_pipeline


def test_retry_reads_previous_trading_day():
    src = inspect.getsource(daily_pipeline._register_schedules) if hasattr(
        daily_pipeline, "_register_schedules") else inspect.getsource(daily_pipeline)
    assert "previous_trading_day" in src, "重试必须判断上一交易日, 否则凌晨空转"
    assert "override_start_date" in src


def test_pipeline_job_accepts_optional_day_override(monkeypatch, tmp_path):
    """2026-11-06 00:00~07:00 的 8 次补跑全部 TypeError: `_inner()` 不收参数。

    两种调用形态必须都成立:
    - cron 任务: APScheduler 直接调, 0 个位置参数;
    - 补跑任务: `_pipeline_retry` 传目标交易日, 1 个位置参数。

    另外断言「补跑哪天 / 谁触发的」能一路传到 `run_now`（这里用 `fake_pipeline`
    代表它）—— 2026-11-10 的事故是这条链路只在调度路径的 `on_result` 上存在,
    `/api/pipeline/run` 和 `repair_daily` 直接调 run_now 就完全没有状态留痕。
    """
    from app.market_time import cn_today

    calls = []

    def fake_pipeline(*, on_progress=None, state_day=None, trigger="cron"):
        # run_now 现在自己登记状态, 所以这里模拟它记一次
        from app.services.pipeline_state import record_attempt

        record_attempt(tmp_path, state_day or cn_today(), "RESULT", trigger=trigger)
        return "ran"

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

    def fake_task(pipeline_fn, *, state_day=None, trigger="cron"):
        return pipeline_fn(state_day=state_day, trigger=trigger)

    monkeypatch.setattr(
        "app.services.pipeline_state.record_attempt",
        lambda data_dir, day, result, trigger: calls.append((day, trigger, result)),
    )

    cron_job = daily_pipeline._pipeline_with_state(
        fake_task, fake_pipeline, _Repo(), "cron"
    )
    assert cron_job() == "ran"  # 0 参形态
    assert calls[-1] == (cn_today(), "cron", "RESULT")

    retry_job = daily_pipeline._pipeline_with_state(
        fake_task, fake_pipeline, _Repo(), "retry"
    )
    assert retry_job(date(2026, 11, 5)) == "ran"  # 1 参形态
    assert calls[-1] == (date(2026, 11, 5), "retry", "RESULT")


def test_scheduled_task_forwards_state_day_and_trigger(monkeypatch):
    """`_scheduled_pipeline_task` 必须把补跑日/触发来源透传到 pipeline_fn。"""
    seen = {}

    def fake_pipeline(*, on_progress=None, state_day=None, trigger="cron"):
        seen["state_day"] = state_day
        seen["trigger"] = trigger
        return {}

    monkeypatch.setattr(
        daily_pipeline, "_run_tracked",
        lambda fn, label, **kwargs: (fn(**kwargs), True)[1],
    )
    monkeypatch.setattr("app.services.mining_schedule.run_weekly_mining", lambda s: None)

    daily_pipeline._scheduled_pipeline_task(
        fake_pipeline, state_day=date(2026, 11, 5), trigger="retry",
    )
    assert seen == {"state_day": date(2026, 11, 5), "trigger": "retry"}
