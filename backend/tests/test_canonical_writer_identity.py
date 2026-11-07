"""D03: canonical 写入口必须显式声明 writer，facade 不再代填 owner。"""
from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.services.kline_sync import _write_minute_partition
from app.tickflow.repository import (
    CanonicalWriteDeniedError,
    DataStore,
    KlineRepository,
    assert_canonical_write_path,
    canonical_table_for_path,
)


def _daily() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": ["000001.SZ"],
            "date": [date(2026, 11, 6)],
            "open": [10.0],
            "high": [10.5],
            "low": [9.8],
            "close": [10.2],
            "volume": [1000.0],
            "amount": [10200.0],
        }
    )


def _minute() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": ["000001.SZ"],
            "datetime": pl.Series([datetime(2026, 11, 6, 9, 31)], dtype=pl.Datetime("us")),
            "open": [10.0],
            "high": [10.1],
            "low": [9.9],
            "close": [10.05],
            "volume": [100.0],
            "amount": [1005.0],
        }
    )


def test_append_daily_requires_explicit_writer(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    with pytest.raises(TypeError):
        repo.append_daily(_daily())  # type: ignore[call-arg]


def test_append_daily_rejects_non_owner(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    with pytest.raises(CanonicalWriteDeniedError):
        repo.append_daily(_daily(), writer="intraday_persist")


def test_append_daily_accepts_registered_owner(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(_daily(), writer="daily_pipeline")
    out = tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet"
    assert out.exists()
    assert pl.read_parquet(out).height == 1


def test_minute_writer_guard_and_live_exemption(tmp_path):
    with pytest.raises(CanonicalWriteDeniedError):
        _write_minute_partition(
            _minute(), tmp_path / "kline_minute", writer="intraday_persist"
        )
    _write_minute_partition(
        _minute(), tmp_path / "kline_minute", writer="minute_pipeline"
    )
    assert (tmp_path / "kline_minute" / "date=2026-11-06" / "part.parquet").exists()

    # live 表不属于 canonical owner 约束，盘中写入不需要 writer。
    _write_minute_partition(_minute(), tmp_path / "kline_minute_live")
    assert (tmp_path / "kline_minute_live" / "date=2026-11-06" / "part.parquet").exists()


def test_direct_parquet_path_guard_infers_canonical_table(tmp_path):
    path = tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet"
    assert canonical_table_for_path(path) == "kline_daily"
    assert_canonical_write_path(path, "daily_pipeline")
    with pytest.raises(CanonicalWriteDeniedError):
        assert_canonical_write_path(path, "lgdb_ext_backfill")

    ext = tmp_path / "kline_daily_ext" / "date=2026-11-06" / "part.parquet"
    assert canonical_table_for_path(ext) == "kline_daily_ext"
    assert_canonical_write_path(ext, "lgdb_ext_backfill")

    # 非 canonical 表（如 ext_data 配置目录）不拦截
    other = tmp_path / "ext_data" / "hot" / "part.parquet"
    assert canonical_table_for_path(other) is None
    assert_canonical_write_path(other, None)
