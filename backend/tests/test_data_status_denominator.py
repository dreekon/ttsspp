"""`/api/data/status` 与 data_health 必须使用同一套可交易分母。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import polars as pl

from app.api import data as data_api
from app.services import data_health

DAY = date(2026, 11, 6)


def _write_dimension(data_dir, name: str, frame: pl.DataFrame) -> None:
    base = data_dir / name
    base.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(base / f"{name}.parquet")


def _write_partition(data_dir, table: str, symbols: list[str]) -> None:
    part = data_dir / table / f"date={DAY.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "symbol": symbols,
            "date": [DAY] * len(symbols),
            "open": [1.0] * len(symbols),
            "high": [1.1] * len(symbols),
            "low": [0.9] * len(symbols),
            "close": [1.0] * len(symbols),
            "volume": [100.0] * len(symbols),
            "amount": [100.0] * len(symbols),
        }
    ).write_parquet(part / "part.parquet")


class _StockRepo:
    def __init__(self, data_dir):
        self.store = SimpleNamespace(data_dir=data_dir)


class _EtfRepo(_StockRepo):
    def execute_one(self, sql, params=None):
        return (100, "2020-01-02", DAY.isoformat(), 5, 10)


def test_stock_status_uses_tradable_denominator(tmp_path):
    tradable = [f"60000{i}.SH" for i in range(8)]
    _write_dimension(
        tmp_path,
        "instruments",
        pl.DataFrame(
            {
                "symbol": [*tradable, "600099.SH", "600098.SH"],
                "name": [*[f"股票{i}" for i in range(8)], "退市测试", "认购款"],
            }
        ),
    )
    # LOF 混入日K时不计入股票覆盖分子；再故意漏掉一只可交易股票。
    _write_partition(tmp_path, "kline_daily", [*tradable[1:], "160001.SZ"])
    _write_partition(tmp_path, "kline_daily_enriched", [*tradable[1:], "160001.SZ"])

    health = data_health.health_snapshot(tmp_path, target=DAY, families=["stock"])
    status = data_api._safe_aggregate_daily(_StockRepo(tmp_path))

    assert status["symbols_expected"] == health["families"]["stock"]["coverage"]["expected"]
    assert status["symbols_covered"] == health["families"]["stock"]["coverage"]["covered"]
    assert status["symbols_expected"] == 8
    assert status["symbols_covered"] == 7
    assert status["symbols_raw_expected"] == 10
    assert status["symbols_excluded"] == 2


def test_etf_status_uses_tradable_denominator(tmp_path):
    tradable = [f"51000{i}.SH" for i in range(5)]
    _write_dimension(
        tmp_path,
        "instruments_etf",
        pl.DataFrame(
            {
                "symbol": [*tradable, "510099.SH"],
                "name": [*[f"ETF{i}" for i in range(5)], "认购款"],
            }
        ),
    )
    _write_partition(tmp_path, "kline_etf_daily", tradable)
    _write_partition(tmp_path, "kline_etf_enriched", tradable)

    health = data_health.health_snapshot(tmp_path, target=DAY, families=["etf"])
    status = data_api._safe_aggregate_etf_daily(_EtfRepo(tmp_path))

    assert status["symbols_expected"] == health["families"]["etf"]["coverage"]["expected"]
    assert status["symbols_covered"] == health["families"]["etf"]["coverage"]["covered"]
    assert status["symbols_expected"] == 5
    assert status["symbols_covered"] == 5
    assert status["symbols_raw_expected"] == 6
    assert status["symbols_excluded"] == 1
