"""ext 回补的除权参考价列：股票按 pct_chg 分母算，ETF 直接用 pre_close。"""

from __future__ import annotations

import polars as pl
import pytest

from app.services import lgdb_daily_ext_backfill as ext


def test_fetch_symbol_day_computes_ref_close(monkeypatch):
    monkeypatch.setattr(
        ext,
        "lgdb_vals",
        lambda key: [
            {
                "date": "20261019",
                "close": 79.21,
                "pct_chg": -1.69,
                "pre_close": 113.0,
                "volume": 100,
            }
        ],
    )

    row = ext.fetch_symbol_day("688610", "20261019")[0]

    assert row["pre_close"] == pytest.approx(113.0)   # 原始昨收
    assert row["ref_close"] == pytest.approx(80.57, abs=0.005)  # 交易所参考价


def test_write_partition_stock_keeps_pct_chg_ref_close(tmp_path):
    frame = pl.DataFrame(
        {
            "symbol": ["688610.SH"],
            "date": ["2026-10-19"],
            "pre_close": [113.0],
            "ref_close": [80.57],
            "pct_chg": [-1.69],
            "source": ["lgdb"],
        }
    )
    ext.write_partition(frame, tmp_path / "kline_daily_ext", "2026-10-19")

    out = pl.read_parquet(tmp_path / "kline_daily_ext/date=2026-10-19/part.parquet")
    assert out["ref_close"][0] == pytest.approx(80.57)
    assert "ref_close" in out.columns


def test_write_partition_etf_uses_pre_close_as_ref_close(tmp_path):
    """ETF ext 的 pre_close 本身就是除权参考价，不能被 pct_chg 量化噪声覆盖。"""
    frame = pl.DataFrame(
        {
            "symbol": ["510300.SH"],
            "date": ["2026-11-06"],
            "pre_close": [4.005],
            "ref_close": [4.0123],
            "pct_chg": [0.1],
            "source": ["lgdb"],
        }
    )
    ext.write_partition(frame, tmp_path / "kline_etf_daily_ext", "2026-11-06")

    out = pl.read_parquet(tmp_path / "kline_etf_daily_ext/date=2026-11-06/part.parquet")
    assert out["ref_close"][0] == pytest.approx(4.005)
