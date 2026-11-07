from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.tickflow.repository import CanonicalWriteDeniedError, DataStore, KlineRepository


def _daily(day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [day],
        "open": [close],
        "high": [close],
        "low": [close],
        "close": [close],
        "volume": [1000.0],
        "amount": [close * 1000],
    })


def _minute(day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "datetime": [datetime.combine(day, datetime.min.time()).replace(hour=9, minute=30)],
        "open": [close],
        "high": [close],
        "low": [close],
        "close": [close],
        "volume": [100.0],
        "amount": [close * 100],
        "source": ["gtimg"],
    })


def test_canonical_writer_guard_rejects_non_owner(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    frame = _daily(date(2026, 11, 6), 10.0)

    with pytest.raises(CanonicalWriteDeniedError):
        repo._write_daily_partition(frame, "kline_daily", writer="realtime_quote")

    repo._write_daily_partition(frame, "kline_daily", writer="daily_pipeline")
    assert (tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet").exists()


def test_intraday_writes_only_touch_live_tables(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    repo.flush_live_daily(_daily(day, 10.0))
    repo.flush_live_enriched_asset("stock", _daily(day, 10.0))

    assert (tmp_path / "kline_daily_live" / f"date={day}" / "part.parquet").exists()
    assert (tmp_path / "kline_daily_enriched_live" / f"date={day}" / "part.parquet").exists()
    assert not (tmp_path / "kline_daily" / f"date={day}").exists()
    assert not (tmp_path / "kline_daily_enriched" / f"date={day}").exists()


def test_auto_read_uses_live_until_canonical_publishes(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    yesterday = date(2026, 11, 5)
    today = date(2026, 11, 6)

    repo.append_enriched(_daily(yesterday, 10.0))
    repo.flush_live_enriched_asset("stock", _daily(today, 11.0))

    auto = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="auto",
    )
    canonical = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="canonical",
    )
    live = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="live",
    )

    assert auto.sort("date")["date"].to_list() == [yesterday, today]
    assert auto["close"].to_list() == [10.0, 11.0]
    assert canonical["date"].to_list() == [yesterday]
    assert live["date"].to_list() == [today]


def test_canonical_publish_supersedes_live_for_same_day(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    repo.flush_live_enriched_asset("stock", _daily(day, 11.0))
    repo.append_enriched(_daily(day, 10.5))

    auto = repo.get_daily_asset(
        "stock", "600000.SH", day, day, columns=["date", "close"], phase="auto",
    )
    assert auto["close"].to_list() == [10.5]


def test_minute_read_falls_back_to_live_and_prefers_canonical(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    live_dir = tmp_path / "kline_minute_live" / f"date={day}"
    live_dir.mkdir(parents=True)
    _minute(day, 11.0).write_parquet(live_dir / "part.parquet")

    assert repo.get_minute("600000.SH", day)["close"].to_list() == [11.0]
    assert repo.get_minute("600000.SH", day, include_live=False).is_empty()

    canonical_dir = tmp_path / "kline_minute" / f"date={day}"
    canonical_dir.mkdir(parents=True)
    _minute(day, 10.5).write_parquet(canonical_dir / "part.parquet")

    assert repo.get_minute("600000.SH", day)["close"].to_list() == [10.5]
