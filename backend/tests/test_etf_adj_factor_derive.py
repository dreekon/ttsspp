"""ETF 复权因子反推：昨收必须对齐「上一交易日」，缺分区不得造伪信号。"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from app.services.etf_adj_factor_derive import (
    classify_review,
    derive_events,
    ext_missing_dates,
    first_daily_date,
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


def test_first_daily_date_is_earliest_bar_of_affected_symbols(gap_dir):
    """重算起点必须是标的自己的第一根K线, 不是最早事件日。

    前复权改的是**事件之前**所有行的比例: 只从事件日重算会在除权日凭空
    造出一根 ex_factor 的假跳空（实测 560020.SH 2026-07-09 -4.9%）。
    """
    # gap_dir: d1..d4 四个交易日, 510300 / 159915 各四根
    assert first_daily_date(gap_dir, ["510300", "159915"]) == dt.date(2026, 10, 21)


def test_first_daily_date_ignores_symbols_without_bars(gap_dir):
    assert first_daily_date(gap_dir, ["510300"]) == dt.date(2026, 10, 21)
    assert first_daily_date(gap_dir, ["不存在的标的"]) == dt.date(1990, 1, 1)


def test_first_daily_date_missing_daily_dir_raises(tmp_path):
    with pytest.raises(ValueError, match="找不到日K分区"):
        first_daily_date(tmp_path, ["510300"])


def test_new_event_changes_ratios_only_before_the_event():
    """这条断言是 `first_daily_date` 的存在理由，不是前复权本身的实现细节。

    前复权 = raw × cumprod_at_D / cumprod_total。新增 E 日事件 f 后，
    E 当天及之后的比例不变，**E 之前每一行都要再除一次 f**
    （ex_factor 是 pre/post，前复权把历史价按 1/f 缩放）。
    因此「从事件日重算」必然把历史切成两半：前段旧比例、后段新比例，
    除权日当天多出一根假跳空。
    """
    from app.indicators.pipeline import _apply_adj_factor

    days = [dt.date(2026, 7, d) for d in (6, 7, 8, 9, 10)]
    raw = pl.DataFrame(
        {
            "symbol": ["560020.SH"] * 5,
            "date": days,
            "close": [1.05, 1.043, 1.051, 1.035, 1.038],
        }
    )

    def _event(d: dt.date, f: float) -> pl.DataFrame:
        return pl.DataFrame(
            {"symbol": ["560020.SH"], "trade_date": [d], "ex_factor": [f]},
            schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
        )

    early = dt.date(2026, 7, 9)
    late = dt.date(2026, 7, 10)
    # 实测值：560020.SH 2026-11-11 除权，ex_factor = 1.03512
    f_early, f_late = 1.03512, 0.9

    one = _apply_adj_factor(raw, _event(early, f_early)).sort("date")
    two = _apply_adj_factor(
        raw, pl.concat([_event(early, f_early), _event(late, f_late)])
    ).sort("date")

    # 无因子 → 原始价；单事件 → 事件日及之后等于 raw，之前除以 ex_factor
    assert _apply_adj_factor(raw, pl.DataFrame()).sort("date")["close"].to_list() == (
        raw["close"].to_list()
    )
    assert one["close"].to_list()[3:] == pytest.approx(raw["close"].to_list()[3:])
    assert one["close"].to_list()[:3] == pytest.approx(
        [c / f_early for c in raw["close"].to_list()[:3]]
    )

    # 追加更晚的事件：E 之后不变，E 之前整体再除以 f_late
    assert two["close"].to_list()[4] == pytest.approx(one["close"].to_list()[4])
    assert two["close"].to_list()[:4] == pytest.approx(
        [c / f_late for c in one["close"].to_list()[:4]]
    )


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


# ── 事件源接线：旁路失败不得阻断 ext 反推 ────────────────────────────


def test_event_source_failure_is_reported_not_raised(tmp_path, monkeypatch):
    """AxData 不可用 → 返回 (空表, 错误)，而不是抛异常。

    事件源只补 2014–2025 的历史；它挂了不该让当日全市场因子一起停摆。
    但「源不可用」必须显式返回，否则会被误读成「这段时间没有除权」。
    """
    from app.services import etf_adj_factor_from_events as from_events
    from app.services.etf_adj_factor_derive import _event_rows

    def _boom(*args, **kwargs):
        raise RuntimeError("axdata down")

    monkeypatch.setattr(from_events, "derive", _boom)
    rows, stats = _event_rows(tmp_path)

    assert rows.is_empty()
    assert "axdata down" in stats["error"]


def test_event_source_rows_are_returned_on_success(tmp_path, monkeypatch):
    from app.services import etf_adj_factor_from_events as from_events
    from app.services.etf_adj_factor_derive import _event_rows

    expected = pl.DataFrame(
        {
            "symbol": ["159558.SZ"],
            "trade_date": [dt.date(2026, 7, 9)],
            "ex_factor": [3.0],
            "source": ["derived"],
        }
    )
    monkeypatch.setattr(from_events, "derive", lambda *a, **k: expected)
    rows, stats = _event_rows(tmp_path)

    assert stats == {}
    assert rows["ex_factor"].to_list() == [3.0]
