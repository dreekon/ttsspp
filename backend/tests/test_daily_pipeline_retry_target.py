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


# ───────────────────────── _pipeline_retry_tick (问题 2a/2b) ─────────────────────────


from datetime import datetime  # noqa: E402

import polars as pl  # noqa: E402

from app.services import pipeline_state as ps  # noqa: E402

D_PREV, D_TODAY = date(2026, 11, 23), date(2026, 11, 24)


def _write_calendar(data_dir, days) -> None:
    path = data_dir / "trading_calendar" / "all.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "date": days,
        "is_open": [True] * len(days),
        "source": ["test"] * len(days),
        "updated_at": [None] * len(days),
    }).write_parquet(path)


def _write_state(data_dir, day, *, core_ready: bool, streak: int = 0,
                 escalated: bool = False, probe_at: str | None = None) -> None:
    state = {
        "date": day.isoformat(),
        "core_ready": core_ready,
        "attempts": [
            {"trigger": "retry", "core_ready": core_ready} for _ in range(streak)
        ],
    }
    if escalated:
        state["retry_escalated_at"] = "2026-11-24 00:00:00"
    if probe_at:
        state["recovery_probe_at"] = probe_at
    path = data_dir / ps.STATE_DIR / f"{day.isoformat()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(__import__("json").dumps(state), encoding="utf-8")


class _Recorder:
    def __init__(self):
        self.runs = []
        self.notifies = []

    def run(self, day_override):
        self.runs.append(day_override)

    def notify(self, target, msg):
        self.notifies.append((target, msg))


def _tick(data_dir, now, rec):
    return daily_pipeline._pipeline_retry_tick(
        data_dir, now, run=rec.run, notify=rec.notify)


class TestRetryTarget:
    def test_early_morning_prev_ready_skips(self, tmp_path):
        """00:30 且上一交易日已就绪 → 不把未收盘的当天当目标, 直接跳过。"""
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        _write_state(tmp_path, D_PREV, core_ready=True)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "skip_ready"
        assert rec.runs == [] and rec.notifies == []

    def test_early_morning_prev_not_ready_runs_prev(self, tmp_path):
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        _write_state(tmp_path, D_PREV, core_ready=False)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "run"
        assert rec.runs == [D_PREV]

    def test_evening_prev_not_ready_runs_prev(self, tmp_path):
        """20:30 保留既有优先级: 上一交易日未就绪时补它。"""
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        _write_state(tmp_path, D_PREV, core_ready=False)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 20, 30), rec) == "run"
        assert rec.runs == [D_PREV]

    def test_evening_prev_ready_runs_today(self, tmp_path):
        """20:30 且上一交易日已就绪 → 补当天(None 表示今天)。"""
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        _write_state(tmp_path, D_PREV, core_ready=True)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 20, 30), rec) == "run"
        assert rec.runs == [None]


class TestRetryBreaker:
    def _broken_target(self, tmp_path, *, escalated: bool = True):
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        _write_state(tmp_path, D_PREV, core_ready=False, streak=3, escalated=escalated)

    def test_cooling_down_skips_without_notify(self, tmp_path):
        _write_calendar(tmp_path, [D_PREV, D_TODAY])
        # 00:15 刚探测过一次 → 00:30 仍在 4 小时冷却内
        _write_state(tmp_path, D_PREV, core_ready=False, streak=3, escalated=True,
                     probe_at="2026-11-24 00:15:00")
        before = ps.load_state(tmp_path, D_PREV)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "skip_escalated"
        assert rec.runs == [] and rec.notifies == []
        after = ps.load_state(tmp_path, D_PREV)
        assert after["attempts"] == before["attempts"]
        assert after["retry_escalated_at"] == before["retry_escalated_at"]

    def test_probe_after_cooldown_runs_without_notify(self, tmp_path):
        self._broken_target(tmp_path)
        rec = _Recorder()
        # 首次探测(无 recovery_probe_at) → 补跑一次且不告警
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "probe"
        assert rec.runs == [D_PREV] and rec.notifies == []
        assert ps.load_state(tmp_path, D_PREV)["recovery_probe_at"] == "2026-11-24 00:30:00"
        # 冷却内再调一次 → 跳过
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 40), rec) == "skip_escalated"
        assert rec.runs == [D_PREV] and rec.notifies == []

    def test_escalation_notifies_exactly_once(self, tmp_path):
        self._broken_target(tmp_path, escalated=False)
        rec = _Recorder()
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "escalate"
        assert len(rec.notifies) == 1 and rec.runs == []
        # 之后每轮(含探测)都不再告警
        assert _tick(tmp_path, datetime(2026, 11, 24, 1, 30), rec) == "probe"
        assert _tick(tmp_path, datetime(2026, 11, 24, 2, 30), rec) == "skip_escalated"
        assert len(rec.notifies) == 1

    def test_probe_success_makes_target_ready_and_review_can_start(self, tmp_path):
        """探测补跑成功后 → 下一轮 skip_ready; 复盘的就绪门立即放行(问题 3)。"""
        import asyncio

        self._broken_target(tmp_path)

        def _run(day_override):
            # 模拟一轮完整管道: 状态登记恢复就绪
            p = tmp_path / ps.STATE_DIR / f"{D_PREV.isoformat()}.json"
            import json

            state = json.loads(p.read_text(encoding="utf-8"))
            state["core_ready"] = True
            state.setdefault("attempts", []).append({"trigger": "retry", "core_ready": True})
            p.write_text(json.dumps(state), encoding="utf-8")

        rec = _Recorder()
        rec.run = _run
        assert _tick(tmp_path, datetime(2026, 11, 24, 0, 30), rec) == "probe"
        assert _tick(tmp_path, datetime(2026, 11, 24, 1, 30), rec) == "skip_ready"
        assert asyncio.run(daily_pipeline._wait_core_ready(tmp_path, D_PREV)) is True
