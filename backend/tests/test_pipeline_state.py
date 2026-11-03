"""盘后管道「当日数据就绪」判定 —— 防止 2026-11-02 那种「上游没数据照跑」复发。

事故复盘: 19:00 跑管道时 fuyao 收盘数据还没到 (`done, 0 days`)、LGDB 估值索引
也没有该日, 管道照常往下走, regime 用盘中快照当收盘价算出涨停 51 (真值 126),
之后数据补全也没有重算。这里锁定判定口径与状态记录行为。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.services import pipeline_state as ps

DAY = date(2026, 11, 2)
UNIVERSE = 5890


def _write_enriched(data_dir, day: date, rows: int, *, close_basis: bool = True) -> None:
    """写一个 enriched 分区。

    `close_basis=True` 模拟收盘定版 (quote_ts 全是 15:00:xx);
    `False` 模拟盘中/回补写入 (quote_ts 全空) —— 2026-11-03 19:00 那次就是这个形态。
    """
    part = data_dir / "kline_daily_enriched" / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    ts = None
    if close_basis:
        from datetime import datetime as _dt, timezone as _tz

        ts = int(_dt(day.year, day.month, day.day, 7, 0, 30, tzinfo=_tz.utc).timestamp() * 1000)
    pl.DataFrame(
        {
            "symbol": [f"{i:06d}.SZ" for i in range(rows)],
            "quote_ts": [ts] * rows,
        }
    ).write_parquet(part / "part.parquet")


def _result(**over) -> dict:
    base = {
        "universe_size": UNIVERSE,
        "daily_days": 1,
        "enriched_days": 1,
        "ext_backfill_rows": 5600,
        "ext_backfill_error": None,
        "minute_rows": 4,
        "stage_errors": [],
    }
    base.update(over)
    return base


def test_core_ready_when_daily_and_enriched_complete(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is True
    assert ready["ext_ready"] is True
    assert ready["missing"] == []


def test_not_ready_when_intraday_not_close_settled(tmp_path):
    """2026-11-03 的真实形态: 分区行数够 (5569/5890), 但 quote_ts 全空。

    那是盘中/回补写入的数据。用它算涨跌停家数会把「此刻正封板」当成「收盘封板」——
    2026-11-02 的 regime 涨停写成 51 (真值 126) 就是这么来的。
    `daily_days` 判不出这种情况 (它恒为 0, 见 daily_pipeline 的 `done, 0 days`)。
    """
    _write_enriched(tmp_path, DAY, 5570, close_basis=False)
    ready = ps.compute_readiness(_result(daily_days=0), tmp_path, DAY)
    assert ready["core_ready"] is False
    assert ready["close_basis"] == 0.0
    assert any("收盘定版" in m for m in ready["missing"])


def test_daily_days_zero_alone_does_not_block(tmp_path):
    """`daily_days` 恒为 0 是管道的既有语义, 不能拿它当「数据没到」的判据。"""
    _write_enriched(tmp_path, DAY, 5570, close_basis=True)
    ready = ps.compute_readiness(_result(daily_days=0), tmp_path, DAY)
    assert ready["core_ready"] is True


def test_not_ready_when_enriched_is_only_a_fragment(tmp_path):
    """11-02 19:01 那次 enriched 只重算了 3 只有除权的标的。

    `enriched_days=1` 看着像成功, 实际覆盖 3/5890。必须按行数比例判, 不能只看
    enriched_days。
    """
    _write_enriched(tmp_path, DAY, 3, close_basis=True)
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is False
    assert any("覆盖率" in m for m in ready["missing"])
    assert ready["coverage"] < ps.ENRICHED_COVERAGE_MIN


def test_missing_enriched_partition_entirely(tmp_path):
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is False
    assert ready["enriched_rows"] == 0


def test_ext_zero_rows_is_reported_but_does_not_block_core(tmp_path):
    """扩展字段缺了只记缺失, 不把 core_ready 打成 False (2026-10-23 既定口径)。"""
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(_result(ext_backfill_rows=0), tmp_path, DAY)
    assert ready["core_ready"] is True
    assert ready["ext_ready"] is False
    assert any("估值 ext" in m for m in ready["missing"])


def test_ext_error_is_surfaced_in_missing(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(
        _result(ext_backfill_rows=0, ext_backfill_error="索引中无该日期键"),
        tmp_path,
        DAY,
    )
    assert any("取数出错" in m for m in ready["missing"])


def test_ext_missing_not_reported_when_core_also_missing(tmp_path):
    """核心都没到时, 不再罗列增强层缺失 —— 免得淹没真正的原因。"""
    _write_enriched(tmp_path, DAY, 0)
    ready = ps.compute_readiness(_result(daily_days=0, ext_backfill_rows=0), tmp_path, DAY)
    assert not any("估值 ext" in m for m in ready["missing"])


def test_record_attempt_appends_history(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    _write_enriched(tmp_path, DAY, 5570, close_basis=False)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert len(state["attempts"]) == 2
    assert [a["trigger"] for a in state["attempts"]] == ["cron", "retry"]
    assert state["attempts"][0]["core_ready"] is True
    assert state["attempts"][1]["core_ready"] is False
    assert state["core_ready"] is False


def test_record_attempt_records_upstream_snapshot(tmp_path):
    """downstream(regime) 据此判断「上游后来补齐了 → 该重算」。"""
    _write_enriched(tmp_path, DAY, 5570, close_basis=False)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert state["upstream"]["close_basis"] == 0.0
    assert state["upstream"]["enriched_rows"] == 5570

    # 上游补齐(收盘定版)后, 快照必须变化, 以便判定「该重算」
    _write_enriched(tmp_path, DAY, 5570, close_basis=True)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert state["upstream"]["close_basis"] > 0.9


def test_core_ready_false_without_state_file(tmp_path):
    """19:00 那次根本没跑成(服务重启/崩溃) 时, 重试必须兜底 → 返回 False。"""
    assert ps.core_ready(tmp_path, DAY) is False


def test_core_ready_reads_written_state(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert ps.core_ready(tmp_path, DAY) is True


def test_missing_summary_without_state(tmp_path):
    missing = ps.missing_summary(tmp_path, DAY)
    assert len(missing) == 1
    assert "完全没有运行记录" in missing[0]


def test_missing_summary_reports_gaps(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(ext_backfill_rows=0), trigger="cron")
    missing = ps.missing_summary(tmp_path, DAY)
    assert any("估值 ext" in m for m in missing)


def test_corrupt_state_file_does_not_raise(tmp_path):
    path = tmp_path / ps.STATE_DIR / f"{DAY.isoformat()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert ps.load_state(tmp_path, DAY) is None
    assert ps.core_ready(tmp_path, DAY) is False

    # 损坏后仍能重建并写入
    _write_enriched(tmp_path, DAY, 5570)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert state["core_ready"] is True


def test_attempts_capped(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    for _ in range(25):
        state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert len(state["attempts"]) == 20


@pytest.mark.parametrize("rows,expected", [(5570, True), (5350, True), (5200, False)])
def test_coverage_threshold(tmp_path, rows, expected):
    _write_enriched(tmp_path, DAY, rows)
    assert ps.compute_readiness(_result(), tmp_path, DAY)["core_ready"] is expected
