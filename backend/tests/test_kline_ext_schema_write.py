"""ext 落盘契约 (`app.services.kline_ext_schema`) 的写分区语义。

2026-11-13 从 `lgdb_daily_ext_backfill` 逐字搬到本模块（LGDB 回补工具已删），
这里钉住搬迁后仍然必须成立的两条口径 —— 它们决定除权日的 `ref_close` 正确性。
"""

from __future__ import annotations

import polars as pl
import pytest
from app.services import kline_ext_schema as ext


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


def test_write_partition_is_idempotent_and_dedups(tmp_path):
    frame = pl.DataFrame(
        {
            "symbol": ["688610.SH"],
            "date": ["2026-10-19"],
            "pre_close": [113.0],
            "pct_chg": [-1.69],
            "source": ["lgdb"],
        }
    )
    out_dir = tmp_path / "kline_daily_ext"
    ext.write_partition(frame, out_dir, "2026-10-19")
    ext.write_partition(frame, out_dir, "2026-10-19")

    out = pl.read_parquet(out_dir / "date=2026-10-19" / "part.parquet")
    assert out.height == 1
    assert out.columns == list(ext.SCHEMA)
