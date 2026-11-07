"""Repository 新写入必须遵守 schema registry。

历史分区保持原样；这里只锁定 `_write_daily_partition`、实时 merge 和 repair
路径的新写入契约，防止列序/缺列继续扩散。
"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.services import schema_registry
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 11, 6)


def _daily(symbol: str = "600000.SH") -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [symbol],
            "date": [DAY],
            "open": [9.9],
            "high": [10.2],
            "low": [9.8],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
        }
    )


def test_daily_write_fills_contract_columns_and_order(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))

    repo._write_daily_partition(_daily(), "kline_daily", writer="daily_pipeline")

    out = pl.read_parquet(tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet")
    assert out.columns == list(schema_registry.get_schema("kline_daily").names)
    assert out["quote_ts"].to_list() == [None]


def test_daily_write_preserves_repair_audit_column(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    frame = _daily().with_columns(pl.lit("manual").alias("repair_source"))

    repo._write_daily_partition(frame, "kline_daily", writer="daily_pipeline")

    out = pl.read_parquet(tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet")
    assert out.columns[-1] == "repair_source"
    assert out["repair_source"].to_list() == ["manual"]


def test_etf_live_merge_does_not_erase_existing_source(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    original = _daily("510300.SH").with_columns(pl.lit("lgdb_backfill").alias("source"))
    # live 层是盘中唯一写入目标；canonical 由盘后 owner 发布。
    repo.flush_live_daily_asset("etf", original)

    partial = _daily("510300.SH").with_columns(pl.lit(10.1).alias("close"))
    repo.merge_live_daily_asset("etf", partial)

    out = pl.read_parquet(tmp_path / "kline_etf_daily_live" / "date=2026-11-06" / "part.parquet")
    assert out.columns == list(schema_registry.get_schema("kline_etf_daily_live").names)
    assert out["close"].to_list() == [10.1]
    assert out["source"].to_list() == ["lgdb_backfill"]
    assert not (tmp_path / "kline_etf_daily" / "date=2026-11-06" / "part.parquet").exists()


def test_live_merge_does_not_erase_existing_quote_ts(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    original = _daily().with_columns(pl.lit(123456789).alias("quote_ts"))
    repo.flush_live_daily(original)

    partial = _daily().with_columns(pl.lit(10.2).alias("close"))
    repo.merge_live_daily_asset("stock", partial)

    out = pl.read_parquet(tmp_path / "kline_daily_live" / "date=2026-11-06" / "part.parquet")
    assert out["close"].to_list() == [10.2]
    assert out["quote_ts"].to_list() == [123456789]
    assert not (tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet").exists()
