"""LGDB ext 分流必须以当前维表为准，不能用历史 kline_daily 并集。"""

from __future__ import annotations

import polars as pl

from app.services.lgdb_daily_ext_backfill import classify, load_symbol_sets


def _write_dimension(data_dir, name: str, symbols: list[str]) -> None:
    base = data_dir / name
    base.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols}).write_parquet(base / f"{name}.parquet")


def _write_partition(data_dir, table: str, symbols: list[str]) -> None:
    part = data_dir / table / "date=2026-11-05"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": symbols,
            "date": ["2026-11-05"] * len(symbols),
            "open": [1.0] * len(symbols),
            "high": [1.1] * len(symbols),
            "low": [0.9] * len(symbols),
            "close": [1.0] * len(symbols),
            "volume": [100.0] * len(symbols),
            "amount": [100.0] * len(symbols),
        }
    ).write_parquet(part / "part.parquet")


def test_dimension_wins_over_historical_daily_union(tmp_path):
    # 160105 曾出现在 kline_daily 历史里，但当前维表明确把它归为 ETF。
    _write_dimension(tmp_path, "instruments", ["600001.SH", "920025.BJ", "160105.SZ"])
    _write_dimension(tmp_path, "instruments_etf", ["160105.SZ"])
    _write_partition(tmp_path, "kline_daily", ["600001.SH", "160105.SZ"])
    _write_partition(tmp_path, "kline_etf_daily", ["160105.SZ"])

    stocks, etfs = load_symbol_sets(tmp_path)

    assert "160105.SZ" not in stocks
    assert "160105.SZ" in etfs
    assert {"600001.SH", "920025.BJ"} <= stocks
    assert classify("160105.SZ", stocks, etfs) == "etf"
    assert classify("920025.BJ", stocks, etfs) == "stock"
    # 维表都没有的基金码归 ETF，避免再次污染股票 ext。
    assert classify("164606.SZ", stocks, etfs) == "etf"


def test_falls_back_to_historical_union_when_dimensions_missing(tmp_path):
    _write_partition(tmp_path, "kline_daily", ["600001.SH"])
    _write_partition(tmp_path, "kline_etf_daily", ["510300.SH"])

    stocks, etfs = load_symbol_sets(tmp_path)

    assert stocks == {"600001.SH"}
    assert etfs == {"510300.SH"}
    assert classify("600001.SH", stocks, etfs) == "stock"
    assert classify("510300.SH", stocks, etfs) == "etf"
