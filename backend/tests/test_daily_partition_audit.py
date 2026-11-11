"""分区品种审计 —— 锁定「只增不减」这条不变量, 以及 2026-11-04 那类回归能被检出。

背景: kline_etf_daily 11-03 2176 行 → 11-04 2109 行(丢 87 只 REIT/LOF, 且 source
列消失), 而管道的 core_ready 只看股票 enriched 行数, 全程显示"就绪"。审计器就是
把「相邻交易日品种只应增加」这条隐性契约变成可执行断言。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.services import daily_partition_audit as audit

D1 = "2026-11-03"
D2 = "2026-11-04"


def _write(data_dir, table: str, day: str, symbols: list[str], *, source: str | None = "gtimg_agg"):
    part = data_dir / table / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    data = {"symbol": symbols, "date": [day] * len(symbols)}
    if source is not None:
        data["source"] = [source] * len(symbols)
    pl.DataFrame(data).write_parquet(part / "part.parquet")


def test_no_loss_is_ok(tmp_path):
    syms = [f"{510000 + i:06d}.SH" for i in range(10)]
    _write(tmp_path, "kline_etf_daily", D1, syms)
    _write(tmp_path, "kline_etf_daily", D2, syms + ["588000.SH"])
    d = audit.diff_day(tmp_path, "kline_etf_daily", D2, D1)
    assert d.rows == 11
    assert d.lost == []
    assert d.gained == ["588000.SH"]
    assert audit.is_regression(d) is False


def test_symbol_loss_is_regression(tmp_path):
    syms = [f"{510000 + i:06d}.SH" for i in range(50)]
    _write(tmp_path, "kline_etf_daily", D1, syms)
    _write(tmp_path, "kline_etf_daily", D2, syms[:40])
    d = audit.diff_day(tmp_path, "kline_etf_daily", D2, D1)
    assert len(d.lost) == 10
    assert audit.is_regression(d) is True
    assert "减少" in audit.format_audit([d])


def test_stream_named_partition_is_not_read_as_empty(tmp_path):
    """流式落盘 (part-stream-0.parquet) 的分区不得被当成空分区。

    回归: 2026-11-10 的 kline_daily 只落了 part-stream-0.parquet, 审计只认
    part.parquet → 读到 0 行 → 误报「较前一交易日少 5573 只」→ enriched 缓存
    整晚 fail-closed, 接口 409。
    """
    syms = [f"{510000 + i:06d}.SH" for i in range(10)]
    _write(tmp_path, "kline_daily", D1, syms)
    part = tmp_path / "kline_daily" / f"date={D2}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": syms, "date": [D2] * len(syms)}).write_parquet(
        part / "part-stream-0.parquet"
    )

    d = audit.diff_day(tmp_path, "kline_daily", D2, D1)
    assert d.rows == len(syms)
    assert d.lost == []
    assert audit.is_regression(d) is False


def test_stream_and_part_files_are_read_together(tmp_path):
    """同一分区同时存在 part.parquet 与 part-stream-*.parquet 时合并读取。"""
    part = tmp_path / "kline_daily" / f"date={D2}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": ["600000.SH"], "date": [D2]}).write_parquet(part / "part.parquet")
    pl.DataFrame({"symbol": ["600001.SH"], "date": [D2]}).write_parquet(part / "part-stream-0.parquet")

    syms, _ = audit.partition_symbols(part.glob("part*.parquet"))
    assert sorted(syms) == ["600000.SH", "600001.SH"]


def test_small_churn_is_tolerated(tmp_path):
    """退市/换标带来的零星减少不该天天报警。"""
    syms = [f"{510000 + i:06d}.SH" for i in range(100)]
    _write(tmp_path, "kline_etf_daily", D1, syms)
    _write(tmp_path, "kline_etf_daily", D2, syms[2:])
    d = audit.diff_day(tmp_path, "kline_etf_daily", D2, D1)
    assert len(d.lost) == 2
    assert audit.is_regression(d) is False


def test_symbol_loss_tolerance_scales_with_universe():
    """大盘子按 1% 放宽: 4 只停牌不再算丢品种, 4% 的事故仍会被抓。"""
    assert audit.symbol_loss_tolerance(10) == 3
    assert audit.symbol_loss_tolerance(568) == 5
    assert audit.symbol_loss_tolerance(5570) == 55


def test_missing_source_column_is_flagged(tmp_path):
    syms = [f"{510000 + i:06d}.SH" for i in range(10)]
    _write(tmp_path, "kline_etf_daily", D1, syms, source="gtimg_agg")
    _write(tmp_path, "kline_etf_daily", D2, syms, source=None)
    d = audit.diff_day(tmp_path, "kline_etf_daily", D2, D1)
    assert d.has_source_col is False
    text = audit.format_audit([d])
    assert "source" in text


def test_audit_daily_partitions_reports_each_day(tmp_path):
    syms = [f"{510000 + i:06d}.SH" for i in range(20)]
    for day, n in ((D1, 20), (D2, 10)):
        _write(tmp_path, "kline_etf_daily", day, syms[:n])
    diffs = audit.audit_daily_partitions(tmp_path, tables=("kline_etf_daily",))
    assert [d.day for d in diffs] == [D1, D2]
    assert diffs[1].prev_day == D1
    assert len(diffs[1].lost) == 10


# ---- 写前守卫: 整分区替换会丢品种时返回原因 (给覆写型写入路径用) ----

def test_partition_regression_detects_loss():
    existing = pl.DataFrame({"symbol": [f"{510000 + i:06d}.SH" for i in range(30)]})
    incoming = existing.head(5)
    reason = audit.partition_regression(existing, incoming)
    assert reason is not None
    assert "25" in reason


def test_partition_regression_allows_merge():
    existing = pl.DataFrame({"symbol": [f"{510000 + i:06d}.SH" for i in range(10)]})
    incoming = pl.DataFrame({"symbol": [f"{520000 + i:06d}.SH" for i in range(10)]})
    merged = pl.concat([existing, incoming]).unique(subset=["symbol"])
    assert audit.partition_regression(existing, merged) is None


def test_partition_regression_rejects_empty_write():
    """空帧覆盖整个分区是最坏的一种覆盖 —— 必须拦, 不能当"没变化"放行。"""
    existing = pl.DataFrame({"symbol": [f"{510000 + i:06d}.SH" for i in range(10)]})
    reason = audit.partition_regression(existing, pl.DataFrame())
    assert reason is not None
    assert "空" in reason


def test_partition_regression_uses_ratio_tolerance():
    """写前守卫与自检同口径: 大盘子允许 1% 的停牌/退市, 不能仍卡在固定 3 只。"""
    existing = pl.DataFrame({"symbol": [f"{510000 + i:06d}.SH" for i in range(1000)]})
    # 1000 只 → 容差 max(3, 10) = 10; 丢 5 只应放行。
    assert audit.partition_regression(existing, existing.head(995)) is None
    # 丢 11 只超过 1% → 拒绝。
    assert audit.partition_regression(existing, existing.head(989)) is not None


# ---- 整分区覆写的写前守卫 (flush_live_daily_asset) ----

def test_flush_live_rejects_shrunken_overwrite(tmp_path):
    """覆写型写入: 新帧少品种超过容差 → 拒绝, 保留更全的现存分区。

    复刻 2026-11-04: 2176 只的分区被 2109 只的帧整块替换。
    """
    from datetime import date as _date

    from app.tickflow.repository import KlineRepository

    table = "kline_etf_daily_live"
    syms = [f"{510000 + i:06d}.SH" for i in range(50)]
    _write(tmp_path, table, D1, syms)

    repo = KlineRepository.__new__(KlineRepository)  # 不跑真实初始化
    repo.store = type("S", (), {"data_dir": tmp_path})()
    from threading import Lock

    repo._write_lock = Lock()

    bad = pl.DataFrame({
        "symbol": syms[:20],
        "date": [_date(2026, 11, 3)] * 20,
    })
    repo.flush_live_daily_asset("etf", bad)

    kept = pl.read_parquet(tmp_path / table / f"date={D1}" / "part.parquet")
    assert kept.height == 50, "覆盖不全的帧不该把更全的分区换掉"


def test_flush_live_allows_complete_overwrite(tmp_path):
    from datetime import date as _date
    from threading import Lock

    from app.tickflow.repository import KlineRepository

    table = "kline_etf_daily_live"
    syms = [f"{510000 + i:06d}.SH" for i in range(50)]
    _write(tmp_path, table, D1, syms)

    repo = KlineRepository.__new__(KlineRepository)
    repo.store = type("S", (), {"data_dir": tmp_path})()
    repo._write_lock = Lock()

    full = pl.DataFrame({"symbol": syms, "date": [_date(2026, 11, 3)] * 50})
    repo.flush_live_daily_asset("etf", full)
    kept = pl.read_parquet(tmp_path / table / f"date={D1}" / "part.parquet")
    assert kept.height == 50
