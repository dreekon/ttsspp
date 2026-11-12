"""事件反推 ETF 复权因子：基线、LOF 分流、合理性守卫。

三个口径各有一个真实事件钉住，全部来自 2026-11-12 的实测：

1. **基线** —— 新浪 hfq.js 的 `1900-01-01` 哨兵行被丢弃后，首条事件没有前一行。
   不补 `s_前=1, u_前=0` 的话纯拆分基金整只消失（159558.SZ 2026-07-09）。
2. **LOF 分流** —— `16xxxx` 段的 `s` 是单位换算不是折算（161903.SZ 2010-01-20
   `s` 1.0 → 0.0298，当日价格只跌 4.9%），必须只走分红通道。
3. **守卫** —— 参考价必须为正，且隐含涨跌幅不能超出正常波动。
"""

from __future__ import annotations

import datetime as dt

import polars as pl
import pytest

from app.services.etf_adj_factor_from_events import (
    BASELINE_DIVIDEND,
    BASELINE_SPLIT,
    MAX_IMPLIED_MOVE,
    drop_repeated_states,
    events_to_rows,
    is_lof,
    review_against_provider,
)


def _events(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "instrument_id": [r["symbol"] for r in rows],
            "trade_date": [r["date"] for r in rows],
            "accumulated_dividend": [r["u"] for r in rows],
            "accumulated_split": [r["s"] for r in rows],
        }
    )


def _daily(rows: list[dict]) -> pl.DataFrame:
    """`(symbol, date) → prev_close, cur_close`，即 `load_daily_prev` 的输出形状。"""
    return pl.DataFrame(
        {
            "symbol": [r["symbol"] for r in rows],
            "trade_date": [r["date"] for r in rows],
            "prev_close": [r["prev"] for r in rows],
            "cur_close": [r["close"] for r in rows],
        }
    )


# ── 基线 ────────────────────────────────────────────────────────────


def test_baseline_constants_match_sina_sentinel():
    """新浪哨兵行是 `s=1, u=0`；基线必须与之一致。"""
    assert BASELINE_SPLIT == 1.0
    assert BASELINE_DIVIDEND == 0.0


def test_single_split_event_survives_without_predecessor():
    """159558.SZ 只有一条事件（3:1 拆分），首行必须能算出因子。

    实测：2026-07-08 收 4.215，2026-07-09 拆分后参考价 1.405 = 4.215 / 3，
    因子 3.0。不补基线时这一行整条消失。
    """
    events = _events([{"symbol": "159558.SZ", "date": dt.date(2026, 7, 9), "s": 3.0, "u": 0.0}])
    daily = _daily(
        [{"symbol": "159558.SZ", "date": dt.date(2026, 7, 9), "prev": 4.215, "close": 1.546}]
    )

    out = events_to_rows(events, daily)

    assert out.height == 1
    assert out["ex_factor"][0] == pytest.approx(3.0, abs=1e-6)
    assert out["source"][0] == "derived"


def test_first_cash_dividend_uses_zero_baseline():
    """510300.SH 首笔分红 0.033（累计值），本次分红额就是 0.033 - 0 = 0.033。"""
    events = _events([{"symbol": "510300.SH", "date": dt.date(2012, 12, 18), "s": 1.0, "u": 0.033}])
    daily = _daily(
        [{"symbol": "510300.SH", "date": dt.date(2012, 12, 18), "prev": 2.5, "close": 2.47}]
    )

    out = events_to_rows(events, daily)

    assert out.height == 1
    # ref = 2.5 - 0.033 = 2.467 → factor = 2.5 / 2.467
    assert out["ex_factor"][0] == pytest.approx(2.5 / 2.467, abs=1e-6)


def test_dividend_and_split_same_day_follow_exchange_formula():
    """同日既分红又折算：`(P − D) / (1 + S)`，分红先减再缩放。

    159922.SZ 2024-12-02 实测：前收 6.159，每份派 0.1292，1 份折 2.5 份
    （`s` 1.117386 → 2.793465）。正确参考价 (6.159−0.1292)/2.5 = 2.411920，
    收盘 2.374 → 隐含 −1.57%。写成 `P/2.5 − 0.1292` 会得到 2.3344（隐含 +1.70%），
    因子差 3.2%。
    """
    events = _events(
        [
            {"symbol": "159922.SZ", "date": dt.date(2022, 2, 18), "s": 1.117386, "u": 0.0},
            {"symbol": "159922.SZ", "date": dt.date(2024, 12, 2), "s": 2.793465, "u": 0.1292},
        ]
    )
    daily = _daily(
        [
            {"symbol": "159922.SZ", "date": dt.date(2022, 2, 18), "prev": 5.0, "close": 5.0},
            {"symbol": "159922.SZ", "date": dt.date(2024, 12, 2), "prev": 6.159, "close": 2.374},
        ]
    )

    out = events_to_rows(events, daily)
    row = out.filter(pl.col("trade_date") == dt.date(2024, 12, 2))

    assert row.height == 1
    assert row["ex_factor"][0] == pytest.approx(6.159 / 2.41192, abs=1e-5)
    # 错式会给出 6.159 / 2.3344，两者差 3.2%，必须能区分开。
    assert row["ex_factor"][0] != pytest.approx(6.159 / 2.3344, abs=1e-3)


def test_consecutive_dividends_use_differences_not_totals():
    """累计值必须差分：0.757 → 0.880 是 0.123，不是 0.880。"""
    events = _events(
        [
            {"symbol": "510300.SH", "date": dt.date(2025, 6, 18), "s": 1.0, "u": 0.757},
            {"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "s": 1.0, "u": 0.880},
        ]
    )
    daily = _daily(
        [
            {"symbol": "510300.SH", "date": dt.date(2025, 6, 18), "prev": 4.10, "close": 4.05},
            # 实测：2026-01-16 收 4.859，2026-01-19 参考价 4.736 = 4.859 - 0.123
            {"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "prev": 4.859, "close": 4.80},
        ]
    )

    out = events_to_rows(events, daily)

    second = out.filter(pl.col("trade_date") == dt.date(2026, 1, 19))
    assert second["ex_factor"][0] == pytest.approx(4.859 / 4.736, abs=1e-5)


def test_repeated_state_is_not_a_new_event():
    """新浪把同一累计值挂在两天上：510500.SH 2022-08-26 与 08-29 都是 s=0.321081。

    照搬会推出 08-26 一条 +14.3% 的假因子 —— 它落在正常拆分区间内，任何阈值
    都拦不住。按「与上一行 (s,u) 相同 ⇒ 无新信息」去重，保留连续段最后一行。
    """
    events = _events(
        [
            {"symbol": "510500.SH", "date": dt.date(2015, 4, 15), "s": 0.280325, "u": 0.0},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 26), "s": 0.321081, "u": 0.0},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 29), "s": 0.321081, "u": 0.0},
        ]
    )

    kept = drop_repeated_states(events)

    assert kept.height == 2
    assert kept["trade_date"].to_list() == [dt.date(2015, 4, 15), dt.date(2022, 8, 29)]


def test_repeated_state_removes_the_fake_factor():
    """去重后 08-26 不再产出假因子；08-29 的隐含涨跌幅收敛到 -0.06%。"""
    events = _events(
        [
            # 2015 那次折算提供了 08-29 的 `s_前`，缺了它参考价会被算成 22.5。
            {"symbol": "510500.SH", "date": dt.date(2015, 4, 15), "s": 0.280325, "u": 0.0},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 26), "s": 0.321081, "u": 0.0},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 29), "s": 0.321081, "u": 0.0},
        ]
    )
    daily = _daily(
        [
            {"symbol": "510500.SH", "date": dt.date(2015, 4, 15), "prev": 2.243, "close": 7.818},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 26), "prev": 7.236, "close": 7.22},
            {"symbol": "510500.SH", "date": dt.date(2022, 8, 29), "prev": 7.22, "close": 6.30},
        ]
    )

    out = events_to_rows(events, daily)

    dates = out["trade_date"].to_list()
    assert dt.date(2022, 8, 26) not in dates, "重复状态的那一行不该产出因子"
    assert dt.date(2022, 8, 29) in dates
    # ref = 7.22 × 0.280325/0.321081 = 6.3035 → 隐含 -0.06%
    assert out.filter(pl.col("trade_date") == dt.date(2022, 8, 29))["ex_factor"][0] == pytest.approx(
        7.22 / 6.3035, abs=1e-4
    )


def test_distinct_dividend_days_are_all_kept():
    """去重只看 (s,u) 是否完全相同，不能把连续分红误删。"""
    events = _events(
        [
            {"symbol": "510300.SH", "date": dt.date(2025, 6, 18), "s": 1.0, "u": 0.757},
            {"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "s": 1.0, "u": 0.880},
        ]
    )
    assert drop_repeated_states(events).height == 2


# ── LOF 分流 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", ["161903", "160611", "163801", "162703", "160706"])
def test_lof_segments_are_recognised(code):
    assert is_lof(f"{code}.SZ") is True


@pytest.mark.parametrize("code", ["159558", "510300", "512480", "588710", "159915"])
def test_etf_segments_are_not_lof(code):
    assert is_lof(f"{code}.SZ") is False


def test_lof_ignores_split_channel():
    """161903.SZ 2010-01-20：`s` 1.0 → 0.0298 是单位换算，不是 33.6:1 折算。

    真实价格 0.895 → 0.851（-4.9%）。若按 `s` 缩放，参考价会算成 30.0，
    隐含涨跌幅 -97%。只走分红通道（本例无分红）时因子为 1，不产生事件。
    """
    events = _events([{"symbol": "161903.SZ", "date": dt.date(2010, 1, 20), "s": 0.0298, "u": 0.0}])
    daily = _daily(
        [{"symbol": "161903.SZ", "date": dt.date(2010, 1, 20), "prev": 0.895, "close": 0.851}]
    )

    out = events_to_rows(events, daily)

    # 因子 = 1（无分红、无折算）→ 低于 TOL，不落事件。
    assert out.height == 0


def test_etf_honours_split_channel():
    """同一形状的 `s` 跳变，在 ETF 段必须参与计算。"""
    events = _events([{"symbol": "510500.SH", "date": dt.date(2015, 4, 15), "s": 0.280325, "u": 0.0}])
    daily = _daily(
        [{"symbol": "510500.SH", "date": dt.date(2015, 4, 15), "prev": 2.243, "close": 8.1}]
    )

    out = events_to_rows(events, daily)

    assert out.height == 1
    # ref = 2.243 × 1 / 0.280325 = 8.0014 → factor ≈ 0.2803
    assert out["ex_factor"][0] == pytest.approx(0.280325, abs=1e-4)


# ── 守卫 ────────────────────────────────────────────────────────────


def test_tiny_factor_deviation_is_not_an_event():
    """|factor-1| <= 1e-3 视为无除权（价格取整噪声）。"""
    events = _events([{"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "s": 1.0, "u": 0.0002}])
    daily = _daily(
        [{"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "prev": 4.0, "close": 4.0}]
    )

    assert events_to_rows(events, daily).height == 0


def test_implausible_move_is_rejected():
    """隐含涨跌幅超过阈值 → 事件口径错，不落库。"""
    events = _events([{"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "s": 1.0, "u": 1.5}])
    daily = _daily(
        [{"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "prev": 4.0, "close": 4.0}]
    )

    assert events_to_rows(events, daily).height == 0
    assert MAX_IMPLIED_MOVE <= 0.25


def test_rows_without_matching_daily_bar_are_dropped():
    """事件日没有日K（未上市/退市后）→ 无法取昨收，跳过而不是猜。"""
    events = _events([{"symbol": "159999.SZ", "date": dt.date(2026, 7, 9), "s": 3.0, "u": 0.0}])
    daily = _daily(
        [{"symbol": "510300.SH", "date": dt.date(2026, 7, 9), "prev": 4.0, "close": 4.0}]
    )

    assert events_to_rows(events, daily).height == 0


def test_empty_inputs_do_not_raise():
    empty_events = pl.DataFrame(
        schema={
            "instrument_id": pl.String,
            "trade_date": pl.Date,
            "accumulated_dividend": pl.Float64,
            "accumulated_split": pl.Float64,
        }
    )
    empty_daily = pl.DataFrame(
        schema={
            "symbol": pl.String,
            "trade_date": pl.Date,
            "prev_close": pl.Float64,
            "cur_close": pl.Float64,
        }
    )

    assert events_to_rows(empty_events, empty_daily).height == 0
    assert events_to_rows(empty_events, _daily(
        [{"symbol": "510300.SH", "date": dt.date(2026, 1, 19), "prev": 4.0, "close": 4.0}]
    )).height == 0


# ── provider 比对 ───────────────────────────────────────────────────


def test_provider_review_flags_disagreement():
    """事件推导值与 provider 偏离 >1% → 进复核清单（不删行）。"""
    rows = pl.DataFrame(
        {
            "symbol": ["510500.SH", "510300.SH"],
            "trade_date": [dt.date(2022, 8, 26), dt.date(2026, 1, 19)],
            "ex_factor": [1.14539, 1.0259],
            "source": ["derived", "derived"],
        }
    )
    existing = pl.DataFrame(
        {
            "symbol": ["510500.SH", "510300.SH"],
            "trade_date": [dt.date(2022, 8, 26), dt.date(2026, 1, 19)],
            "ex_factor": [1.0, 1.0259],
            "source": ["provider", "provider"],
        }
    )

    review = review_against_provider(rows, existing)

    assert review.height == 1
    assert review["symbol"][0] == "510500.SH"


def test_provider_review_ignores_derived_existing_rows():
    """只有 `source=provider` 的行才算权威，derived 存量不能拿来对打自己。"""
    rows = pl.DataFrame(
        {
            "symbol": ["510500.SH"],
            "trade_date": [dt.date(2022, 8, 26)],
            "ex_factor": [1.14539],
            "source": ["derived"],
        }
    )
    existing = pl.DataFrame(
        {
            "symbol": ["510500.SH"],
            "trade_date": [dt.date(2022, 8, 26)],
            "ex_factor": [1.0],
            "source": ["derived"],
        }
    )

    assert review_against_provider(rows, existing).height == 0


def test_provider_review_tolerates_missing_columns():
    rows = pl.DataFrame({"symbol": ["510500.SH"], "trade_date": [dt.date(2022, 8, 26)],
                         "ex_factor": [1.1]})
    assert review_against_provider(rows, pl.DataFrame()).height == 0
