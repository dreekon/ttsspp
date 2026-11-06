"""ETF 复权因子反推：昨收必须对齐「上一交易日」，缺分区不得造伪信号。"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from app.services.etf_adj_factor_derive import (
    classify_review,
    derive_events,
    ext_missing_dates,
    is_split_factor,
    split_review,
)


def _write(data_dir, sub: str, frames: dict[dt.date, pl.DataFrame]) -> None:
    for day, df in frames.items():
        part = data_dir / sub / f"date={day.isoformat()}"
        part.mkdir(parents=True, exist_ok=True)
        df.write_parquet(part / "part.parquet")


def _daily(days, closes: dict[str, list[float]]) -> dict[dt.date, pl.DataFrame]:
    out = {}
    for i, day in enumerate(days):
        out[day] = pl.DataFrame(
            {
                "symbol": list(closes),
                "date": [day] * len(closes),
                "close": [v[i] for v in closes.values()],
            }
        )
    return out


def _ext(days, pre: dict[str, list[float | None]]) -> dict[dt.date, pl.DataFrame]:
    """ext 的 pre_close = 除权参考价（ETF 口径，与股票表相反）。"""
    out = {}
    for i, day in enumerate(days):
        out[day] = pl.DataFrame(
            {
                "symbol": list(pre),
                "date": [day] * len(pre),
                "pre_close": [v[i] for v in pre.values()],
            }
        )
    return out


@pytest.fixture()
def gap_dir(tmp_path):
    """d1..d4 四个交易日；ext 缺 d2 —— 老实现在 d3 会误判全市场除权。"""
    d1, d2, d3, d4 = (dt.date(2026, 10, 21) + dt.timedelta(days=i) for i in range(4))
    days = [d1, d2, d3, d4]
    closes = {"510300": [4.0, 4.1, 4.2, 4.3], "159915": [2.0, 2.05, 2.1, 2.15]}
    # 前收：d2=4.1 / 2.05, d3=4.2 / 2.1, d4=4.3 / 2.15（无除权 → pre_close 等于真实昨收）
    pre = {"510300": [None, 4.0, 4.1, 4.2], "159915": [None, 2.0, 2.05, 2.1]}
    _write(tmp_path, "kline_etf_daily", _daily(days, closes))
    _write(tmp_path, "kline_etf_daily_ext", _ext([d1, d3, d4], {
        k: [v[0], v[2], v[3]] for k, v in pre.items()
    }))
    return tmp_path


def test_missing_ext_partition_does_not_fake_ex_rights(gap_dir):
    stats: dict = {}
    events = derive_events(gap_dir, stats=stats)
    # d3 的昨收取自完整日K(d2)，与 pct_chg 自洽 → 不产生事件
    assert events.is_empty(), events
    assert stats["prev_gap"] == 0
    assert stats["joined"] == 4  # d2 无 ext 行（inner join 掉），d3/d4 × 2 只


def test_stale_prev_is_skipped_when_daily_lacks_day(tmp_path):
    """日K自己缺日时，昨收会退到更早 → 必须跳过，不能当成除权。"""
    d1, d2, d3 = (dt.date(2026, 11, 2) + dt.timedelta(days=i) for i in range(3))
    _write(tmp_path, "kline_etf_daily", _daily([d1, d3], {"510300": [4.0, 4.3]}))
    _write(tmp_path, "kline_etf_daily_ext", _ext([d1, d3], {"510300": [None, 4.15]}))
    cal_dir = tmp_path / "trading_calendar"
    cal_dir.mkdir()
    pl.DataFrame(
        {"date": [d1, d2, d3], "is_open": [True, True, True]}
    ).write_parquet(cal_dir / "all.parquet")
    stats: dict = {}
    events = derive_events(tmp_path, stats=stats)
    assert events.is_empty(), events
    assert stats["prev_gap"] == 1


def test_real_ex_rights_still_detected(gap_dir):
    """非缺日场景下真实分红/折算仍要能反推出来。"""
    d = dt.date(2026, 11, 2)
    _write(gap_dir, "kline_etf_daily", {d: pl.DataFrame(
        {"symbol": ["510300"], "date": [d], "close": [3.8]}
    )})
    _write(gap_dir, "kline_etf_daily_ext", {d: pl.DataFrame(
        {"symbol": ["510300"], "date": [d], "pre_close": [3.8]}
    )})
    events = derive_events(gap_dir)
    row = events.filter(pl.col("trade_date") == d)
    assert row.height == 1
    # 昨收 4.3（11-05 上次收盘） / 除权参考价 3.8 = 1.1316
    assert row["ex_factor"][0] == pytest.approx(4.3 / 3.8, rel=1e-4)
    clean, review = split_review(events)
    assert review.is_empty()
    assert clean.height == events.height


def test_ext_missing_dates(gap_dir):
    missing = ext_missing_dates(gap_dir)
    assert missing == ["2026-10-22"]


def test_split_factor_accepts_near_integer_ratios():
    # 实测 17 行复核事件：3x/4x/5x 份额折算，偏离整数倍最多 0.052%
    assert is_split_factor(3.0)
    assert is_split_factor(3.00156)
    assert is_split_factor(2.999153)
    assert is_split_factor(3.998408)
    assert is_split_factor(5.001002)
    # 非整数倍、越界或异常值仍要人工判断
    assert not is_split_factor(1.4)
    assert not is_split_factor(0.4)
    assert not is_split_factor(None)


def test_classify_review_moves_only_splits():
    review = pl.DataFrame(
        {
            "symbol": ["159320.SZ", "510300.SH"],
            "trade_date": [dt.date(2026, 7, 15), dt.date(2026, 7, 16)],
            "ex_factor": [3.00156, 1.4],
        }
    )
    splits, remaining = classify_review(review)

    assert splits["symbol"].to_list() == ["159320.SZ"]
    assert remaining["symbol"].to_list() == ["510300.SH"]
