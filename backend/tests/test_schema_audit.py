"""schema_audit 只读报告的行为，不依赖真实 data/。"""

from __future__ import annotations

from datetime import date

import polars as pl

from app.services import schema_audit, schema_registry


def _write(data_dir, table: str, day: str, frame: pl.DataFrame) -> None:
    part = data_dir / table / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(part / "part.parquet")


def _daily() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 11, 6)],
            "open": [9.9],
            "high": [10.2],
            "low": [9.8],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
            "quote_ts": [1],
        }
    )


def test_audit_reports_historical_drift_but_recent_can_be_clean(tmp_path):
    legacy = _daily().select("symbol", "close", "open", "high", "low", "volume", "amount", "date")
    _write(tmp_path, "kline_daily", "2026-11-05", legacy)
    _write(tmp_path, "kline_daily", "2026-11-06", _daily())

    audit = schema_audit.audit_table(tmp_path, "kline_daily", last=1)

    assert audit.files == 2
    assert len(audit.variants) == 2
    assert audit.recent_files == 1
    assert audit.recent_drift == []


def test_audit_marks_latest_schema_drift(tmp_path):
    legacy = _daily().select("symbol", "close", "open", "high", "low", "volume", "amount", "date")
    _write(tmp_path, "kline_daily", "2026-11-06", legacy)

    audit = schema_audit.audit_table(tmp_path, "kline_daily", last=1)

    assert len(audit.recent_drift) == 1
    assert "quote_ts" in audit.recent_drift[0].missing
    assert audit.recent_drift[0].order_ok is False


def test_audit_allows_repair_source_extra(tmp_path):
    frame = _daily().with_columns(pl.lit("2026-11-05").alias("repair_source"))
    _write(tmp_path, "kline_daily", "2026-11-06", frame)

    audit = schema_audit.audit_table(tmp_path, "kline_daily", last=1)

    assert audit.recent_drift == []
    assert schema_registry.get_schema("kline_daily").allowed_extra == ("repair_source",)


def test_audit_tables_summary(tmp_path):
    _write(tmp_path, "kline_daily", "2026-11-06", _daily())

    report = schema_audit.audit_tables(tmp_path, ["kline_daily"], last=1)

    assert report["summary"]["tables"] == 1
    assert report["summary"]["files"] == 1
    assert report["summary"]["drifted"] == []


def test_null_column_is_compatible_with_contract_dtype(tmp_path):
    frame = pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "name": ["测试"],
            "code": ["600000"],
            "exchange": ["SH"],
            "region": ["CN"],
            "type": ["stock"],
            "listing_date": [None],
            "total_shares": [1.0],
            "float_shares": [1.0],
            "tick_size": [0.01],
            "limit_up": [None],
            "limit_down": [None],
            "as_of": [date(2026, 11, 6)],
        }
    )
    base = tmp_path / "instruments"
    base.mkdir(parents=True)
    frame.write_parquet(base / "instruments.parquet")

    audit = schema_audit.audit_table(tmp_path, "instruments", last=1)

    assert audit.recent_drift == []
