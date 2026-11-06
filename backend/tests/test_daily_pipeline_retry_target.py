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
    """
    from app.market_time import cn_today

    calls = []

    def fake_task(pipeline_fn, *, on_result=None):
        on_result("RESULT")
        return "ran"

    class _Store:
        data_dir = tmp_path

    class _Repo:
        store = _Store()

    monkeypatch.setattr(
        "app.services.pipeline_state.record_attempt",
        lambda data_dir, day, result, trigger: calls.append((day, trigger, result)),
    )

    cron_job = daily_pipeline._pipeline_with_state(
        fake_task, lambda: None, _Repo(), "cron"
    )
    assert cron_job() == "ran"  # 0 参形态
    assert calls[-1] == (cn_today(), "cron", "RESULT")

    retry_job = daily_pipeline._pipeline_with_state(
        fake_task, lambda: None, _Repo(), "retry"
    )
    assert retry_job(date(2026, 11, 5)) == "ran"  # 1 参形态
    assert calls[-1] == (date(2026, 11, 5), "retry", "RESULT")
