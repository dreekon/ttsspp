"""除权参考价口径（2026-11-05 实测结论，见 docs/archive/data-remediation-plan-2026-11-05.md §8.2）。

`kline_daily_ext.pre_close` 是「原始昨收」，`pct_chg` 的分母是「交易所除权参考价」，
两者只在非除权日相等。任何用 `close/pre_close-1` 算涨跌幅的代码都会在除权日错。
"""
from __future__ import annotations

import polars as pl
import pytest

from app.price_limits import add_ref_close, exchange_ref_close, polars_exchange_ref_close


def test_ref_close_matches_exchange_value_on_ex_dividend_day():
    # 688610.SH 2026-10-19（DR 除权日）：原始昨收 113.00，参考价 80.57
    assert exchange_ref_close(79.21, -1.69) == pytest.approx(80.57, abs=0.005)


def test_ref_close_matches_exchange_value_on_normal_day():
    # 002149.SZ 2026-10-19 除权日：参考价 30.01（源 pre_close 一致）
    assert exchange_ref_close(29.71, -1.00) == pytest.approx(30.01, abs=0.005)
    # 非除权日：参考价 == 原始昨收
    assert exchange_ref_close(11.64, -0.85) == pytest.approx(11.74, abs=0.005)


def test_raw_pre_close_is_wrong_on_ex_dividend_day():
    """守住这条语义：除权日不能用 pre_close 算涨跌幅（否则偏差 28pp）。"""
    pre_close_raw = 113.00   # 本地 ext 落盘的「原始昨收」
    close = 79.21
    pct_chg = -1.69
    naive = (close / pre_close_raw - 1) * 100
    assert naive == pytest.approx(-29.90, abs=0.05)      # 错得离谱
    ref = exchange_ref_close(close, pct_chg)
    assert (close / ref - 1) * 100 == pytest.approx(pct_chg, abs=1e-9)


def test_ref_close_rejects_invalid_input():
    assert exchange_ref_close(None, 1.0) is None
    assert exchange_ref_close(0.0, 1.0) is None
    assert exchange_ref_close(float("nan"), 1.0) is None
    assert exchange_ref_close(10.0, -100.0) is None


def test_polars_expr_matches_scalar():
    df = pl.DataFrame({
        "close": [79.21, 29.71, 11.64, None, 0.0],
        "pct_chg": [-1.69, -1.00, -0.85, 1.0, 2.0],
    })
    out = df.select(polars_exchange_ref_close(pl.col("close"), pl.col("pct_chg")).alias("ref"))["ref"]
    assert out[0] == pytest.approx(80.57, abs=0.005)
    assert out[1] == pytest.approx(30.01, abs=0.005)
    assert out[2] == pytest.approx(11.74, abs=0.005)
    assert out[3] is None
    assert out[4] is None


def test_add_ref_close_prefers_existing_column():
    frame = pl.DataFrame({"close": [10.0], "pct_chg": [1.0], "ref_close": [9.9]})
    assert add_ref_close(frame).equals(frame)


def test_add_ref_close_computes_from_close_and_pct_chg():
    frame = pl.DataFrame({"close": [79.21], "pct_chg": [-1.69]})
    out = add_ref_close(frame)
    assert out["ref_close"][0] == pytest.approx(80.57, abs=0.005)


def test_add_ref_close_falls_back_to_pre_close():
    # ETF ext 的 pre_close 本身就是除权参考价
    frame = pl.DataFrame({"pre_close": [3.8]})
    out = add_ref_close(frame)
    assert out["ref_close"][0] == pytest.approx(3.8)


def test_add_ref_close_is_null_when_inputs_missing():
    out = add_ref_close(pl.DataFrame({"symbol": ["600519.SH"]}))
    assert out["ref_close"].to_list() == [None]
