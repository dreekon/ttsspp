"""分区 merge-upsert 的 quote_ts 语义：权威行不得继承盘中时间戳。"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 11, 10)
SYMBOL = "158030.SZ"
INTRADAY_TS = 1794289785000  # 2026-11-10 13:49 左右的盘中快照
# canonical 单写者守卫要求 writer 必须是表 owner；两帧都走同一 owner，
# 模拟「盘中聚合先落、收盘批次后到」。
OWNER = "etf_daily_pipeline"


def _bar(*, close: float, volume: float, quote_ts: int | None) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [SYMBOL],
            "date": [DAY],
            "open": [close],
            "high": [close],
            "low": [close],
            "close": [close],
            "volume": [volume],
            "amount": [volume * close * 100],
            "quote_ts": [quote_ts],
        },
        schema_overrides={"quote_ts": pl.Int64},
    )


def _read(tmp_path) -> pl.DataFrame:
    part = tmp_path / "kline_etf_daily" / f"date={DAY.isoformat()}" / "part.parquet"
    return pl.read_parquet(part)


def test_authoritative_row_does_not_inherit_intraday_quote_ts(tmp_path):
    """盘中先写、收盘权威帧后到：quote_ts 必须清空，否则整分区被判快照。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_etf_daily(
        _bar(close=0.971, volume=19000.0, quote_ts=INTRADAY_TS),
        writer=OWNER,
    )

    repo.append_etf_daily(
        _bar(close=0.974, volume=19206.03, quote_ts=None),
        writer=OWNER,
    )

    out = _read(tmp_path)
    assert out.height == 1
    assert out["close"][0] == pytest.approx(0.974)
    assert out["quote_ts"][0] is None


def test_intraday_row_keeps_its_own_quote_ts(tmp_path):
    """盘中行自己的时间戳要保留，不能一刀切成 null。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_etf_daily(
        _bar(close=0.971, volume=19000.0, quote_ts=INTRADAY_TS),
        writer=OWNER,
    )

    out = _read(tmp_path)
    assert out["quote_ts"][0] == INTRADAY_TS


def test_authoritative_overwrites_stale_intraday_values(tmp_path):
    """权威帧的数值必须落地，不能被旧盘中行盖住。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_etf_daily(
        _bar(close=0.971, volume=19000.0, quote_ts=INTRADAY_TS),
        writer=OWNER,
    )
    repo.append_etf_daily(
        _bar(close=0.974, volume=19206.03, quote_ts=None),
        writer=OWNER,
    )

    out = _read(tmp_path)
    assert out["volume"][0] == pytest.approx(19206.03)


def test_source_still_inherited_when_new_frame_omits_it(tmp_path):
    """source 的继承语义保持不变：补数帧不抹掉已有溯源。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_etf_daily(
        _bar(close=0.971, volume=19000.0, quote_ts=INTRADAY_TS).with_columns(
            pl.lit("gtimg_agg").alias("source")
        ),
        writer=OWNER,
    )
    repo.append_etf_daily(
        _bar(close=0.974, volume=19206.03, quote_ts=None),
        writer=OWNER,
    )

    out = _read(tmp_path)
    assert out["source"][0] == "gtimg_agg"
    assert out["quote_ts"][0] is None
