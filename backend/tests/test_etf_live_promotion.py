"""ETF 日K canonical 必须补齐 live 里日K源不覆盖的品种（2026-11-10）。

现场：2026-11-07 起盘中聚合只写 `kline_etf_daily_live`，canonical 只由日K源
写入；当前主源 axdata 的 `daily` 表不含 508 REIT / 180 封闭基金（全市场仅
2/4 只，ETF 维表是 59/27）。这些品种当天只在 gtimg 分钟聚合里有，于是
canonical 每天比前一交易日少约 80 只，自检判 `symbol_regression`，重拉也补
不回来 —— 11-09 少 102 只、日K自检修补反复失败即由此而来。

补齐只做「canonical 已有该日分区之后的差额」，且只增不减。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.services.index_sync import _promote_live_only_rows
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 11, 9)
CANON = "kline_etf_daily"
CANON_ENRICHED = "kline_etf_enriched"
LIVE = "kline_etf_daily_live"
LIVE_ENRICHED = "kline_etf_enriched_live"


def _daily(symbols: list[str], close: float, source: str | None) -> pl.DataFrame:
    n = len(symbols)
    df = pl.DataFrame({
        "symbol": symbols,
        "date": [DAY] * n,
        "open": [close] * n,
        "high": [close] * n,
        "low": [close] * n,
        "close": [close] * n,
        "volume": [100.0] * n,
        "amount": [close * 100] * n,
    })
    if source is not None:
        df = df.with_columns(pl.lit(source).alias("source"))
    return df


def _enriched(symbols: list[str], close: float) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [DAY] * n,
        "open": [close] * n,
        "high": [close] * n,
        "low": [close] * n,
        "close": [close] * n,
        "volume": [100.0] * n,
        "amount": [close * 100] * n,
        "pct_chg": [0.0] * n,
        "ma5": [close] * n,
        "ma10": [close] * n,
        "ma20": [close] * n,
    })


def _seed(root: Path, table: str, frame: pl.DataFrame) -> Path:
    part = root / table / f"date={DAY}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(part)
    return part


def _repo(tmp_path: Path) -> KlineRepository:
    return KlineRepository(DataStore(tmp_path))


def test_promotes_symbols_only_present_in_live(tmp_path):
    """canonical 缺的品种按 live 原值补入，已有品种不被覆盖。"""
    _seed(tmp_path, CANON, _daily(["510300.SH", "508001.SH"], 1.0, None))
    _seed(tmp_path, LIVE, _daily(["510300.SH", "508001.SH", "180101.SZ"], 2.0, "gtimg_agg"))

    assert _promote_live_only_rows(_repo(tmp_path)) == 1

    got = pl.read_parquet(tmp_path / CANON / f"date={DAY}" / "part.parquet").sort("symbol")
    assert got["symbol"].to_list() == ["180101.SZ", "508001.SH", "510300.SH"]
    rows = {r["symbol"]: r for r in got.to_dicts()}
    # 新补的那只取 live 当日值，并标记非官方源
    assert rows["180101.SZ"]["close"] == 2.0
    assert rows["180101.SZ"]["source"] == "gtimg_agg"
    # 官方已有行保持原值
    assert rows["510300.SH"]["close"] == 1.0


def test_promotion_is_idempotent(tmp_path):
    """重复执行不再写入（append 是 merge-upsert，只增不减）。"""
    _seed(tmp_path, CANON, _daily(["510300.SH"], 1.0, None))
    _seed(tmp_path, LIVE, _daily(["510300.SH", "180101.SZ"], 2.0, "gtimg_agg"))
    repo = _repo(tmp_path)

    assert _promote_live_only_rows(repo) == 1
    assert _promote_live_only_rows(repo) == 0
    got = pl.read_parquet(tmp_path / CANON / f"date={DAY}" / "part.parquet")
    assert got.height == 2


def test_no_promotion_when_live_is_subset(tmp_path):
    """live 是 canonical 的子集时什么都不做。"""
    _seed(tmp_path, CANON, _daily(["510300.SH", "180101.SZ"], 1.0, None))
    _seed(tmp_path, LIVE, _daily(["510300.SH"], 2.0, "gtimg_agg"))

    assert _promote_live_only_rows(_repo(tmp_path)) == 0
    got = pl.read_parquet(tmp_path / CANON / f"date={DAY}" / "part.parquet")
    assert got.height == 2


def test_does_not_create_canonical_partition(tmp_path):
    """canonical 没有该日分区时交给正式同步创建，不用盘中聚合顶替整日。"""
    _seed(tmp_path, LIVE, _daily(["180101.SZ"], 2.0, "gtimg_agg"))

    assert _promote_live_only_rows(_repo(tmp_path)) == 0
    assert not (tmp_path / CANON / f"date={DAY}").exists()


def test_promotes_enriched_rows_for_same_symbols(tmp_path):
    """enriched 也要补，否则读端点扫 enriched 时仍缺这 80 只。"""
    syms = ["510300.SH"]
    _seed(tmp_path, CANON, _daily(syms, 1.0, None))
    _seed(tmp_path, CANON_ENRICHED, _enriched(syms, 1.0))
    _seed(tmp_path, LIVE, _daily(syms + ["180101.SZ"], 2.0, "gtimg_agg"))
    _seed(tmp_path, LIVE_ENRICHED, _enriched(syms + ["180101.SZ"], 2.0))

    assert _promote_live_only_rows(_repo(tmp_path)) == 1
    got = pl.read_parquet(tmp_path / CANON_ENRICHED / f"date={DAY}" / "part.parquet")
    assert sorted(got["symbol"].to_list()) == ["180101.SZ", "510300.SH"]


def test_reads_stream_named_live_partition(tmp_path):
    """live 分区首写落 `part-stream-0.parquet` 时也要能补齐。

    旧实现只拼 `part.parquet`，这种分区会被整段跳过 —— 表现为「canonical 每天
    少 80 只」但日志里什么都没有。
    """
    _seed(tmp_path, CANON, _daily(["510300.SH"], 1.0, None))
    live_dir = tmp_path / LIVE / f"date={DAY}"
    live_dir.mkdir(parents=True, exist_ok=True)
    _daily(["510300.SH", "180101.SZ"], 2.0, "gtimg_agg").write_parquet(
        live_dir / "part-stream-0.parquet"
    )

    assert _promote_live_only_rows(_repo(tmp_path)) == 1

    got = pl.read_parquet(tmp_path / CANON / f"date={DAY}" / "part.parquet")
    assert sorted(got["symbol"].to_list()) == ["180101.SZ", "510300.SH"]


def test_empty_live_partition_dir_is_skipped(tmp_path):
    """live 目录建了但没落文件 ⇒ 不写 canonical，也不抛错。"""
    _seed(tmp_path, CANON, _daily(["510300.SH"], 1.0, None))
    (tmp_path / LIVE / f"date={DAY}").mkdir(parents=True)

    assert _promote_live_only_rows(_repo(tmp_path)) == 0
