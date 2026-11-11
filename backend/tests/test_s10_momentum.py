"""S10 动量口径测试 — 15 日加权斜率 / ATR14 / 候选池排名 / 实时价拼接。

权威口径 = scripts/trading/scripts/s10_live_signal.py。本文件的数值断言是防止
services/s10_momentum.py 与该脚本漂移的护栏（口径不一致会让页面给出错误的
候选池与排名，属于错误金融结果）。
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from app.services import s10_momentum as m


def _rows(closes: list[float], *, start: date = date(2026, 1, 1),
          highs: list[float] | None = None, lows: list[float] | None = None,
          pct_chgs: list[float | None] | None = None) -> list[dict]:
    """构造 LGDB 形态的日K行 (date=YYYYMMDD 整数, 与库内一致)。"""
    out = []
    for i, c in enumerate(closes):
        d = start + timedelta(days=i)
        out.append({
            "date": int(d.strftime("%Y%m%d")),
            "close": c,
            "high": highs[i] if highs else c * 1.01,
            "low": lows[i] if lows else c * 0.99,
            "pct_chg": (pct_chgs[i] if pct_chgs else None),
        })
    return out


def _patch(monkeypatch, rows_by_code: dict[str, list[dict] | None]):
    def fake_fetch(code: str, *, attempts: int = 3):
        return rows_by_code.get(code)

    monkeypatch.setattr(m, "_fetch_rows", fake_fetch)


# ── 指标原语 ──────────────────────────────────────────────
def test_weighted_slope_matches_script_formula():
    # 线性上涨 15 天：加权斜率恒为正值且量级与「日涨幅/均值」同阶
    closes = [10.0 * (1 + 0.01 * i) for i in range(15)]
    slope = m.weighted_slope(closes)
    assert slope is not None and slope > 0
    # 手算同式（指数权重），确认与脚本一致而不是近似
    w = [math.exp(i / 14) for i in range(15)]
    x = list(range(15))
    ws, wx = sum(w), sum(w[i] * x[i] for i in range(15))
    wx2 = sum(w[i] * x[i] * x[i] for i in range(15))
    wy = sum(w[i] * closes[i] for i in range(15))
    wxy = sum(w[i] * x[i] * closes[i] for i in range(15))
    expect = (ws * wxy - wx * wy) / (ws * wx2 - wx * wx) / (wy / ws) * 100
    assert slope == pytest.approx(expect, rel=1e-12)


def test_weighted_slope_returns_none_when_short():
    assert m.weighted_slope([1.0] * 14) is None


def test_adjust_for_ex_dividend_lifts_after_drop():
    closes = [10.0, 10.0, 8.0, 8.1]   # 第 3 根 -20% 视作除息
    pct = [0.0, 0.0, -20.0, 1.25]
    adj = m.adjust_for_ex_dividend(closes, pct)
    # 除息日及其后等比拉升，序列连续（无 -20% 断崖）
    assert adj[2] == pytest.approx(10.0)
    assert adj[3] == pytest.approx(10.125)


def test_atr14_uses_simple_average_of_last_14_tr():
    closes = [10.0] * 20
    highs = [10.5] * 20
    lows = [9.5] * 20
    # TR = max(high-low, |high-prev_close|, |low-prev_close|) = 1.0
    assert m.atr14(highs, lows, closes) == pytest.approx(1.0)
    assert m.atr14(highs[:10], lows[:10], closes[:10]) is None


# ── 候选池与排名 ──────────────────────────────────────────
def test_compute_ranks_pool_by_slope_and_excludes_below_threshold(monkeypatch):
    strong = [10.0 * (1 + 0.03 * i) for i in range(20)]     # 斜率远超 0.085
    mild = [10.0 * (1 + 0.012 * i) for i in range(20)]      # 正斜率但可能仍达标
    flat = [10.0 + (0.02 if i % 2 else -0.02) for i in range(20)]
    _patch(monkeypatch, {
        "AAAAAA": _rows(strong),
        "BBBBBB": _rows(mild),
        "CCCCCC": _rows(flat),
        "DDDDDD": None,      # 取不到日K → fail-closed
    })
    out = m.compute(["AAAAAA", "BBBBBB", "CCCCCC", "DDDDDD"], {}, today=date(2026, 1, 25))

    assert out["AAAAAA"]["in_pool"] is True and out["AAAAAA"]["rank"] == 1
    assert out["DDDDDD"]["slope"] is None and out["DDDDDD"]["rank"] is None
    assert out["DDDDDD"]["basis"] == "unavailable"
    # flat 的斜率 ≈ 0，必然不入池
    assert out["CCCCCC"]["in_pool"] is False
    # 入池者按斜率降序，名次连续
    ranked = sorted((c for c, d in out.items() if d["in_pool"]), key=lambda c: out[c]["rank"])
    assert [out[c]["rank"] for c in ranked] == list(range(1, len(ranked) + 1))
    slopes = [out[c]["slope"] for c in ranked]
    assert slopes == sorted(slopes, reverse=True)


def test_compute_uses_realtime_price_when_kline_is_stale(monkeypatch):
    """LGDB 最新日K不是今天 → 用现价替换最后一根 close（与脚本 load_klines 一致）。"""
    closes = [10.0] * 19 + [10.0]
    rows = _rows(closes)
    _patch(monkeypatch, {"AAAAAA": rows})
    today = date(2026, 1, 25)

    stale = m.compute(["AAAAAA"], {}, today=today)["AAAAAA"]
    assert stale["basis"] == "lgdb_daily"
    assert stale["slope"] == pytest.approx(0.0, abs=1e-9)

    # 现价 +20% 抬高最后一根 → 斜率必须变正（说明现价确实参与了计算）
    live = m.compute(["AAAAAA"], {"AAAAAA": 12.0}, today=today)["AAAAAA"]
    assert live["basis"] == "lgdb_daily+realtime"
    assert live["slope"] > stale["slope"]


def test_compute_keeps_lgdb_close_when_kline_is_today(monkeypatch):
    """LGDB 已有当日收盘（盘后）→ 不用现价覆盖，避免重复计入当日涨幅。"""
    rows = _rows([10.0] * 20)
    rows[-1]["date"] = int(date(2026, 1, 25).strftime("%Y%m%d"))
    _patch(monkeypatch, {"AAAAAA": rows})
    out = m.compute(["AAAAAA"], {"AAAAAA": 20.0}, today=date(2026, 1, 25))["AAAAAA"]
    assert out["basis"] == "lgdb_daily"
    assert out["kline_date"] == "2026-01-25"
    assert out["slope"] == pytest.approx(0.0, abs=1e-9)


def test_strategy_params_match_signal_script_constants():
    p = m.strategy_params()
    assert p == {
        "slope_period": 15, "slope_min": 0.085, "slope_max_buy": 2.55,
        "atr_period": 14, "atr_multiplier": 2.0, "atr_min_stop": 0.85,
        "top_n": 3, "rank_gap_switch": 0.15,
    }


# ── 本地 kline_etf_daily 优先 / LGDB 兜底 ─────────────────────────────
def _local_rows(closes: list[float], *, start: date = date(2026, 1, 1)) -> list[dict]:
    """构造本地表形态的行 (date 为 date 对象, 无 pct_chg)。"""
    return [
        {"date": start + timedelta(days=i), "close": c,
         "high": c * 1.01, "low": c * 0.99}
        for i, c in enumerate(closes)
    ]


def _patch_local(monkeypatch, rows_by_code: dict[str, list[dict] | None]):
    def fake_local(code: str, repo, today=None):
        return rows_by_code.get(code)

    monkeypatch.setattr(m, "_rows_from_local", fake_local)


def test_compute_prefers_local_daily_over_lgdb(monkeypatch):
    """本地有可用序列 → 走 local_daily，且完全不碰 LGDB。"""
    _patch_local(monkeypatch, {"AAAAAA": _local_rows([10.0] * 20)})
    _patch(monkeypatch, {"AAAAAA": None})  # LGDB 不可用也必须有结果

    out = m.compute(["AAAAAA"], {}, today=date(2026, 1, 20), repo=object())["AAAAAA"]
    assert out["basis"] == "local_daily"
    assert out["slope"] == pytest.approx(0.0, abs=1e-9)
    assert out["kline_date"] == "2026-01-20"


def test_compute_falls_back_to_lgdb_when_local_missing(monkeypatch):
    """本地取不到（缺数据/停更/缺日）→ 回落 LGDB，basis 标 lgdb_daily。"""
    _patch_local(monkeypatch, {"AAAAAA": None})
    _patch(monkeypatch, {"AAAAAA": _rows([10.0] * 20)})

    out = m.compute(["AAAAAA"], {}, today=date(2026, 1, 20), repo=object())["AAAAAA"]
    assert out["basis"] == "lgdb_daily"
    assert out["slope"] == pytest.approx(0.0, abs=1e-9)


def test_compute_local_and_lgdb_produce_same_slope(monkeypatch):
    """同一份价格序列，两条取数路径的斜率必须一致（口径不漂移的护栏）。"""
    closes = [10.0 + i * 0.1 for i in range(20)]
    rows_lg = _rows(closes)
    # 用相邻 close 反推 pct_chg，与本地路径的反推口径一致
    for i, r in enumerate(rows_lg):
        r["pct_chg"] = None if i == 0 else (closes[i] / closes[i - 1] - 1) * 100
    _patch(monkeypatch, {"AAAAAA": rows_lg})

    today = date(2026, 1, 20)
    # 只在这一步挂上本地数据，算完立刻还原：这样 repo=None 时才是真正的 LGDB 路径
    with monkeypatch.context() as mp:
        _patch_local(mp, {"AAAAAA": _local_rows(closes)})
        local = m.compute(["AAAAAA"], {}, today=today, repo=object())["AAAAAA"]
    lgdb = m.compute(["AAAAAA"], {}, today=today, repo=None)["AAAAAA"]

    assert local["basis"] == "local_daily"
    assert lgdb["basis"] == "lgdb_daily"
    assert local["slope"] == pytest.approx(lgdb["slope"], abs=1e-9)
    assert local["atr14"] == pytest.approx(lgdb["atr14"], abs=1e-9)


def test_compute_unavailable_when_both_sources_fail(monkeypatch):
    """本地与 LGDB 都取不到 → fail-closed，slope/rank 为 None，不猜。"""
    _patch_local(monkeypatch, {"AAAAAA": None})
    _patch(monkeypatch, {"AAAAAA": None})

    out = m.compute(["AAAAAA"], {}, today=date(2026, 1, 20), repo=object())["AAAAAA"]
    assert out["basis"] == "unavailable"
    assert out["slope"] is None and out["rank"] is None


def test_local_rows_rejects_stale_and_short_sequences(monkeypatch):
    """本地最后一根过旧 / 行数不足 → 返回 None（交给 LGDB 兜底）。"""
    class _FakeDF:
        def __init__(self, rows):
            self._rows = rows

        def is_empty(self):
            return not self._rows

        def sort(self, _col):
            return self

        def tail(self, n):
            self._rows = self._rows[-n:]
            return self

        def to_dicts(self):
            return list(self._rows)

    class _FakeRepo:
        def __init__(self, rows):
            self._rows = rows

        def get_daily_asset(self, *_a, **_kw):
            return _FakeDF(self._rows)

    today = date(2026, 10, 31)
    # 过旧：最后一根在 7 天以外
    stale = _local_rows([10.0] * 20, start=date(2026, 9, 1))
    assert m._rows_from_local("AAAAAA", _FakeRepo(stale), today) is None
    # 行数不足
    short = _local_rows([10.0] * 5, start=date(2026, 10, 20))
    assert m._rows_from_local("AAAAAA", _FakeRepo(short), today) is None
    # 无 repo
    assert m._rows_from_local("AAAAAA", None, today) is None


def test_is_contiguous_detects_missing_trading_day():
    """末尾窗口缺交易日必须判为不连续（2026-10-22 空洞场景）。"""
    # 中间缺 10-22（周三，交易日）
    days = [date(2026, 10, 20), date(2026, 10, 21), date(2026, 10, 23), date(2026, 10, 24)]
    assert m._is_contiguous(days) is False
    # 连续交易日（含正常周末间隔）
    ok = [date(2026, 10, 22), date(2026, 10, 23), date(2026, 10, 26), date(2026, 10, 27)]
    assert m._is_contiguous(ok) is True
    # 少于 2 个点无法判定
    assert m._is_contiguous([date(2026, 10, 22)]) is False


def test_is_contiguous_uses_calendar_holidays(monkeypatch):
    """长假不是缺日：国庆前后两个交易日必须判为连续（按周几会误判为不连续）。"""
    import polars as pl

    from app.services import trading_calendar

    # 2026 国庆休市 10-01 ~ 10-07，10-08 复市
    opened = [date(2026, 9, 30), date(2026, 10, 8), date(2026, 10, 9)]
    fake = pl.DataFrame(
        {
            "date": opened,
            "is_open": [True] * len(opened),
            "source": ["test"] * len(opened),
            "updated_at": [None] * len(opened),
        },
        schema={"date": pl.Date, "is_open": pl.Boolean, "source": pl.Utf8,
                "updated_at": pl.Datetime("us")},
    )
    monkeypatch.setattr(trading_calendar, "load", lambda *_a, **_kw: fake)

    assert m._is_contiguous([date(2026, 9, 30), date(2026, 10, 8)]) is True
    # 跳过 10-08（复市首日）则确属缺日
    assert m._is_contiguous([date(2026, 9, 30), date(2026, 10, 9)]) is False


def test_is_contiguous_falls_back_to_weekdays_outside_calendar_range(monkeypatch):
    """日历覆盖不到的日期仍按周几判定，不能因为表里没有就放过。"""
    import polars as pl

    from app.services import trading_calendar

    fake = pl.DataFrame(
        {
            "date": [date(2026, 1, 5)],
            "is_open": [True],
            "source": ["test"],
            "updated_at": [None],
        },
        schema={"date": pl.Date, "is_open": pl.Boolean, "source": pl.Utf8,
                "updated_at": pl.Datetime("us")},
    )
    monkeypatch.setattr(trading_calendar, "load", lambda *_a, **_kw: fake)

    # 2026-11-10(周二) → 11-12(周四) 中间 11-11 是工作日，表外也要判缺日
    assert m._is_contiguous([date(2026, 11, 10), date(2026, 11, 12)]) is False
    assert m._is_contiguous([date(2026, 11, 13), date(2026, 11, 16)]) is True


def test_symbol_of_maps_exchange_suffix():
    assert m._symbol_of("159915") == "159915.SZ"
    assert m._symbol_of("588000") == "588000.SH"
    assert m._symbol_of("511880") == "511880.SH"
    assert m._symbol_of("501225") == "501225.SH"
