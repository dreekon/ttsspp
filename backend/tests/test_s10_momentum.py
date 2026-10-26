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
