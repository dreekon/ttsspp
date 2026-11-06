"""数据健康快照的纯读取逻辑。"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.services import data_health

DAY = date(2026, 11, 6)


def _daily(symbols: list[str]) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame(
        {
            "symbol": symbols,
            "date": [DAY] * n,
            "open": [1.0] * n,
            "high": [1.1] * n,
            "low": [0.9] * n,
            "close": [1.0] * n,
            "volume": [100.0] * n,
            "amount": [100.0] * n,
            "quote_ts": [1] * n,
        }
    )


def _enriched(symbols: list[str]) -> pl.DataFrame:
    return (
        _daily(symbols)
        .select(
            "symbol",
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
        )
        .with_columns(
            pl.lit(1.0).alias("raw_close"),
            pl.lit(1.1).alias("raw_high"),
            pl.lit(0.9).alias("raw_low"),
            pl.lit(1.0).alias("turnover_rate"),
            pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_ups"),
            pl.lit(0, dtype=pl.UInt32).alias("consecutive_limit_downs"),
            pl.lit(1, dtype=pl.Int64).alias("quote_ts"),
        )
    )


def _ext(symbols: list[str]) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame(
        {
            "symbol": symbols,
            "date": [DAY] * n,
            "pre_close": [1.0] * n,
            "ref_close": [1.0] * n,
            "turnover": [1.0] * n,
            "pct_chg": [0.0] * n,
            "amplitude": [1.0] * n,
            "is_st": [False] * n,
            "vol_ratio": [1.0] * n,
            "total_share": [100] * n,
            "float_share": [100] * n,
            "total_mv": [100] * n,
            "float_mv": [100] * n,
            "pe_ttm": [10.0] * n,
            "pb": [1.0] * n,
            "volume_hand": [1.0] * n,
            "source": ["lgdb"] * n,
        }
    )


def _write(data_dir, table: str, frame: pl.DataFrame) -> None:
    part = data_dir / table / f"date={DAY}"
    part.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(part / "part.parquet")


def _write_instruments(data_dir, symbols: list[str], names: list[str]) -> None:
    base = data_dir / "instruments"
    base.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols, "name": names}).write_parquet(base / "instruments.parquet")


def test_coverage_health_thresholds():
    assert data_health.coverage_health(99, 100)["status"] == "green"
    assert data_health.coverage_health(96, 100)["status"] == "yellow"
    assert data_health.coverage_health(94, 100)["status"] == "red"
    assert data_health.coverage_health(0, 0)["status"] == "unknown"


def test_symbol_boundary_reports_differences():
    out = data_health.symbol_boundary_health(
        "daily", {"a", "b", "c"}, "enriched", {"b", "c", "d"}, tolerance=0
    )
    assert out["left_only"] == 1
    assert out["right_only"] == 1
    assert out["ok"] is False


def test_health_snapshot_detects_coverage_and_ext_gap(tmp_path):
    all_symbols = [f"60000{i}.SH" for i in range(8)]
    _write_instruments(
        tmp_path,
        [*all_symbols, "600099.SH", "600098.SH"],
        [*[f"股票{i}" for i in range(8)], "退市测试", "认购款"],
    )
    _write(tmp_path, "kline_daily", _daily(all_symbols))
    _write(tmp_path, "kline_daily_enriched", _enriched(all_symbols))
    _write(tmp_path, "kline_daily_ext", _ext(all_symbols[:4]))

    report = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])

    stock = report["families"]["stock"]
    assert stock["coverage"]["covered"] == 8
    assert stock["coverage"]["expected"] == 8
    assert stock["coverage"]["status"] == "green"
    assert stock["consistency"]["ok"] is False
    assert any(i["kind"] == "ext_coverage" for i in stock["consistency"]["issues"])
    assert any(i["kind"] == "ext_symbol_boundary" for i in stock["consistency"]["issues"])
    assert report["consistency_ok"] is False
    assert report["status"] == "yellow"


def test_health_snapshot_flags_schema_drift(tmp_path):
    symbol = "600000.SH"
    _write_instruments(tmp_path, [symbol], ["测试"])
    legacy = _daily([symbol]).select(
        "symbol", "close", "open", "high", "low", "volume", "amount", "date"
    )
    _write(tmp_path, "kline_daily", legacy)
    _write(tmp_path, "kline_daily_enriched", _enriched([symbol]))

    report = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])

    assert report["schema_ok"] is False
    assert "kline_daily" in report["schema_drift"]
    assert report["status"] == "red"
