from __future__ import annotations

from datetime import date

import polars as pl

from app.services import schema_registry


def test_normalize_daily_adds_missing_and_orders_contract_columns():
    raw = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 11, 5)],
            "close": [10.0],
            "open": [9.0],
            "high": [10.5],
            "low": [8.8],
            "volume": [100.0],
            "amount": [1000.0],
        }
    )

    out = schema_registry.normalize_frame("kline_daily", raw)

    assert out.columns == list(schema_registry.get_schema("kline_daily").names)
    assert out["quote_ts"].to_list() == [None]
    assert out.schema["quote_ts"] == pl.Int64


def test_normalize_preserves_extra_repair_column_by_default():
    raw = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 11, 5)],
            "open": [9.0],
            "high": [10.5],
            "low": [8.8],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
            "quote_ts": [1],
            "repair_source": ["2026-11-04"],
        }
    )

    out = schema_registry.normalize_frame("kline_daily", raw)

    assert out.columns[-1] == "repair_source"
    assert out["repair_source"].to_list() == ["2026-11-04"]


def test_normalize_can_drop_extra_columns():
    raw = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 11, 5)],
            "open": [9.0],
            "high": [10.5],
            "low": [8.8],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
            "quote_ts": [1],
            "debug": ["x"],
        }
    )

    out = schema_registry.normalize_frame("kline_daily", raw, drop_extra=True)

    assert "debug" not in out.columns
    assert out.columns == list(schema_registry.get_schema("kline_daily").names)


def test_schema_missing_and_order_report_contract_drift():
    raw = pl.DataFrame({"symbol": ["600000.SH"], "close": [10.0]})

    missing = schema_registry.schema_missing("kline_daily", raw)

    assert missing
    assert "date" in missing
    assert schema_registry.column_order_ok("kline_daily", raw) is False


def test_normalize_empty_frame_still_builds_contract_schema():
    out = schema_registry.normalize_frame("kline_etf_daily", pl.DataFrame())

    assert out.is_empty()
    assert out.columns == list(schema_registry.get_schema("kline_etf_daily").names)
