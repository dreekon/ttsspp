"""回补写入口径：白名单只能过滤"新写入"，不能删除既有品种，也不能裁掉既有列。

2026-11-04 现场：`508001.SH` / `180101.SZ` 这类 REIT 在 ETF 维表和日K里都有，
但不在 `kline_etf_daily_ext` 里；回补脚本用「ext∩维表」当白名单，既不给它们写
新行，又把既有分区里的它们当"污染"清掉 —— 一天丢 87 只。以下用例锁死这条边界。

`write_into` 与数据源无关（只做分区合并），LGDB 工具删除后随
`axdata_backfill_lof_etf` 一起保留，运维脚本仍从这里引用。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import polars as pl
import pytest

from app.services.axdata_backfill_lof_etf import write_into

TABLE = "kline_etf_daily"
DAY = "2026-11-04"


def _rows(symbols: list[str], close: float = 1.0) -> list[dict]:
    return [
        {
            "symbol": s,
            "date": DAY,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 100,
            "amount": 100.0,
        }
        for s in symbols
    ]


def _seed(tmp_path: Path, symbols: list[str], *, close: float = 1.0) -> Path:
    """既有分区：带 source / quote_ts 两列，模拟盘中聚合写下的 provisional 分区。"""
    part = tmp_path / TABLE / f"date={DAY}" / "part.parquet"
    part.parent.mkdir(parents=True)
    df = pl.DataFrame(_rows(symbols, close)).with_columns(
        pl.col("date").str.to_date("%Y-%m-%d"),
        pl.lit("gtimg_agg").alias("source"),
        pl.lit(1720000000000, dtype=pl.Int64).alias("quote_ts"),
    )
    df.write_parquet(part)
    return part


def test_keeps_symbols_outside_allowed(tmp_path):
    """白名单外的既有品种必须原样保留（11-04 丢的就是这批 REIT）。"""
    part = _seed(tmp_path, ["510300.SH", "508001.SH", "180101.SZ"])
    report: dict = {}
    write_into(
        tmp_path, TABLE, {DAY: _rows(["510300.SH"], close=2.0)},
        dry_run=False, allowed=["510300.SH"], report=report,
    )
    got = pl.read_parquet(part).sort("symbol")
    assert got["symbol"].to_list() == ["180101.SZ", "508001.SH", "510300.SH"]
    assert report["purged"] == 0
    assert report["kept_outside_allowed"] == 2


def test_purge_only_when_explicitly_requested(tmp_path):
    """清污染必须显式开启，不能是白名单的副作用。"""
    part = _seed(tmp_path, ["510300.SH", "508001.SH"])
    report: dict = {}
    write_into(
        tmp_path, TABLE, {DAY: _rows(["510300.SH"], close=2.0)},
        dry_run=False, allowed=["510300.SH"], purge=True, report=report,
    )
    got = pl.read_parquet(part)
    assert got["symbol"].to_list() == ["510300.SH"]
    assert report["purged"] == 1


def test_preserves_extra_columns(tmp_path):
    """既有分区有 source / quote_ts 时不能被裁成 8 列（11-04 的第二个指纹）。"""
    part = _seed(tmp_path, ["510300.SH"])
    write_into(
        tmp_path, TABLE, {DAY: _rows(["159915.SZ"])},
        dry_run=False, allowed=["510300.SH", "159915.SZ"],
    )
    got = pl.read_parquet(part)
    assert "source" in got.columns and "quote_ts" in got.columns
    src = dict(zip(got["symbol"].to_list(), got["source"].to_list()))
    assert src["510300.SH"] == "gtimg_agg"
    assert src["159915.SZ"] is None


def test_existing_value_wins_by_default(tmp_path):
    """默认"既有值优先"：避免权威源写下的 amount=0 盖掉盘中聚合的真值。"""
    part = _seed(tmp_path, ["160105.SZ"], close=1.154)
    write_into(
        tmp_path, TABLE, {DAY: _rows(["160105.SZ"], close=9.99)},
        dry_run=False, allowed=["160105.SZ"],
    )
    got = pl.read_parquet(part)
    assert got["close"][0] == pytest.approx(1.154)
    assert got["amount"][0] == pytest.approx(100.0)


def test_auth_columns_override_existing(tmp_path):
    """列级权威：盘后权威源可以覆盖价格，但不碰 amount（LOF 的 amount 权威源不可信）。"""
    part = _seed(tmp_path, ["160105.SZ"], close=1.154)
    write_into(
        tmp_path, TABLE, {DAY: _rows(["160105.SZ"], close=1.178)},
        dry_run=False, allowed=["160105.SZ"],
        auth_columns=("open", "high", "low", "close", "volume"),
    )
    got = pl.read_parquet(part)
    assert got["close"][0] == pytest.approx(1.178)
    assert got["amount"][0] == pytest.approx(100.0)  # 未被覆盖


def test_new_partition_guard_blocks_partial_domain(tmp_path):
    """新建分区时若相对参照日大面积缺品，拒绝凭空造一个残缺分区。"""
    report: dict = {}
    existing = [f"{i:06d}.SZ" for i in range(100)]
    write_into(
        tmp_path, TABLE, {DAY: _rows(existing[:50])},
        dry_run=False, allowed=existing,
        reference={"2026-11-04": existing}, report=report,
    )
    assert not (tmp_path / TABLE / f"date={DAY}" / "part.parquet").exists()
    assert report["skipped_guard"] == 1
    assert report["missing_vs_reference"] == 50


def test_new_partition_guard_allows_full_domain(tmp_path):
    """参照日内品种齐全时正常创建。"""
    report: dict = {}
    existing = ["510300.SH", "508001.SH"]
    write_into(
        tmp_path, TABLE, {DAY: _rows(existing)},
        dry_run=False, allowed=existing,
        reference={"2026-11-04": existing}, report=report,
    )
    got = pl.read_parquet(tmp_path / TABLE / f"date={DAY}" / "part.parquet")
    assert got.height == 2
    assert report["skipped_guard"] == 0


def test_fill_columns_marks_only_new_rows(tmp_path):
    """补数行要能打上来源标记，且不影响既有行的 source。"""
    part = _seed(tmp_path, ["510300.SH"])
    write_into(
        tmp_path, TABLE, {DAY: _rows(["508001.SH"])},
        dry_run=False, allowed=["510300.SH", "508001.SH"],
        fill_columns={"source": "axdata"},
    )
    got = pl.read_parquet(part)
    src = dict(zip(got["symbol"].to_list(), got["source"].to_list()))
    assert src["510300.SH"] == "gtimg_agg"
    assert src["508001.SH"] == "axdata"


def test_keep_symbols_purges_pollution_but_keeps_table_members(tmp_path):
    """删除域 = 维表：股票要清掉，维表内的 REIT 必须留下（11-04 与 10-29 的分界）。"""
    part = _seed(tmp_path, ["510300.SH", "508001.SH", "600519.SH"])
    report: dict = {}
    write_into(
        tmp_path, TABLE, {DAY: _rows(["510300.SH"])},
        dry_run=False, allowed=["510300.SH"],
        keep_symbols=["510300.SH", "508001.SH"], report=report,
    )
    got = pl.read_parquet(part)
    assert got["symbol"].to_list() == ["508001.SH", "510300.SH"]
    assert report["purged"] == 1
