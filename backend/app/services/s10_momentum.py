"""S10 动量口径 — 15 日加权斜率 / ATR14 / 候选池排名。

**与 `scripts/trading/scripts/s10_live_signal.py` 同一套公式与参数**（该脚本是 14:50
实盘信号的唯一权威口径）。页面只做只读展示，不参与交易决策；参数若要改，必须先改
交易脚本并重跑回测，再同步本文件的常量。

数据源 = LGDB `日k`（10.10.10.15:7899），与脚本 `lgdb_reader.fetch_klines` 同源：
不走本地 `kline_etf_daily`，因为 LOF（501225/160723）在该表近几日常缺分区，
而 LGDB 日k 是全池齐全的一手历史库。
"""
from __future__ import annotations

import logging
import math
import time
from datetime import date

import httpx

logger = logging.getLogger(__name__)

# ── 策略参数（与 s10_live_signal.py 逐项对齐，改动须同步交易脚本）────────
SLOPE_PERIOD = 15        # 加权线性回归窗口（脚本 weighted_slope period=15）
SLOPE_MIN = 0.085        # 动量下限：slope ≥ 该值才进候选池
SLOPE_MAX_BUY = 2.55     # 买入上限：第 1 名斜率超过此值不追（过热）
ATR_PERIOD = 14          # ATR 周期
ATR_MULTIPLIER = 2.0     # 止损 = 峰值 - 2×ATR14
ATR_MIN_STOP = 0.85      # 止损保底：不低于成本价 × 0.85
TOP_N = 3                # 持仓跌出前 N 名 → 切换
RANK_GAP_SWITCH = 0.15   # 第 2~3 名与第 1 名斜率差距 > 15% → 切换
KLINE_LIMIT = 60         # 取最近 60 根日K（ATR14/ADX 预热足够）

LGDB_URL = "http://10.10.10.15:7899"
_CACHE_TTL = 600.0       # 日K 历史盘后才会变，10 分钟缓存足够（页面 30s 轮询）
_CACHE: dict[str, tuple[float, list[dict]]] = {}

# 加权线性回归预计算常量（指数权重，与脚本 _W/_X/_WS/_WX/_W_DENOM 同式）
_W = [math.exp(i / (SLOPE_PERIOD - 1)) for i in range(SLOPE_PERIOD)]
_X = list(range(SLOPE_PERIOD))
_WS = sum(_W)
_WX = sum(_W[i] * _X[i] for i in range(SLOPE_PERIOD))
_WX2 = sum(_W[i] * _X[i] * _X[i] for i in range(SLOPE_PERIOD))
_W_DENOM = _WS * _WX2 - _WX * _WX


def strategy_params() -> dict:
    """策略参数（页面只读面板与接口自描述共用，单一来源）。"""
    return {
        "slope_period": SLOPE_PERIOD,
        "slope_min": SLOPE_MIN,
        "slope_max_buy": SLOPE_MAX_BUY,
        "atr_period": ATR_PERIOD,
        "atr_multiplier": ATR_MULTIPLIER,
        "atr_min_stop": ATR_MIN_STOP,
        "top_n": TOP_N,
        "rank_gap_switch": RANK_GAP_SWITCH,
    }


def weighted_slope(closes: list[float], period: int = SLOPE_PERIOD) -> float | None:
    """加权线性回归斜率，按均值归一化成百分比（与脚本 weighted_slope 同式）。"""
    if len(closes) < period:
        return None
    y = closes[-period:]
    w = _W if period == SLOPE_PERIOD else [math.exp(i / (period - 1)) for i in range(period)]
    x = _X if period == SLOPE_PERIOD else list(range(period))
    ws = sum(w)
    wx = sum(w[i] * x[i] for i in range(period))
    wx2 = sum(w[i] * x[i] * x[i] for i in range(period))
    denom = ws * wx2 - wx * wx
    if denom == 0:
        return None
    wy = sum(w[i] * y[i] for i in range(period))
    wxy = sum(w[i] * x[i] * y[i] for i in range(period))
    slope = (ws * wxy - wx * wy) / denom
    y_mean = wy / ws
    return slope / y_mean * 100 if y_mean else 0.0


def adjust_for_ex_dividend(closes: list[float], pct_chgs: list[float | None]) -> list[float]:
    """除息日（pct_chg < -15%）等比拉升除息后价格，保持序列连续（与脚本同式）。"""
    adjusted = list(closes)
    for i in range(1, len(adjusted)):
        pc = pct_chgs[i] if i < len(pct_chgs) else None
        if pc is not None and pc < -15:
            ratio = adjusted[i - 1] / adjusted[i] if adjusted[i] else 1
            for j in range(i, len(adjusted)):
                adjusted[j] *= ratio
    return adjusted


def atr14(highs: list[float], lows: list[float], closes: list[float]) -> float | None:
    """ATR14 = 最近 14 个 TR 的简单平均（与脚本 calc_atr14 同式，用未复权价）。"""
    if len(highs) < ATR_PERIOD + 1:
        return None
    tr = []
    for i in range(1, len(highs)):
        hl = highs[i] - lows[i]
        hc = abs(highs[i] - closes[i - 1])
        lc = abs(lows[i] - closes[i - 1])
        tr.append(max(hl, hc, lc))
    if len(tr) < ATR_PERIOD:
        return None
    return sum(tr[-ATR_PERIOD:]) / ATR_PERIOD


# ── LGDB 日K 读取（带重试 + 进程内缓存）──────────────────────────────
def _fetch_rows(code: str, *, attempts: int = 3) -> list[dict] | None:
    """LGDB `日k:<code>:*` → 升序日K行（只保留最近 KLINE_LIMIT 根）。

    桥会间歇性返空 body / 非 JSON（同一请求连发几次随机跳），必须重试；
    连续失败返回 None，由调用方把该标的的动量标为不可用，不伪造数值。
    """
    now = time.time()
    hit = _CACHE.get(code)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    last: Exception | None = None
    for i in range(attempts):
        try:
            r = httpx.get(LGDB_URL, params={"cmd": "vals", "t": f"日k:{code}:*", "json": "1"},
                          timeout=15.0)
            r.raise_for_status()
            if not r.text.strip():
                last = ValueError("empty body")
                continue
            rows = r.json()
            if not isinstance(rows, list) or not rows:
                last = ValueError(f"unexpected payload: {str(rows)[:60]}")
                continue
            rows = [x for x in rows if isinstance(x, dict) and x.get("close") is not None]
            if not rows:
                last = ValueError("no usable rows")
                continue
            rows.sort(key=lambda x: str(x.get("date") or ""))
            rows = rows[-KLINE_LIMIT:]
            _CACHE[code] = (now, rows)
            return rows
        except Exception as e:  # noqa: BLE001
            last = e
        if i + 1 < attempts:
            time.sleep(0.12 * (i + 1))
    logger.warning("S10 动量: LGDB 日k %s 读取失败 (%d 次): %s", code, attempts, last)
    return None


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _norm_date(v) -> str:
    s = str(v or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 and s.isdigit() else s


def compute(codes: list[str], prices: dict[str, float | None],
            today: date | None = None) -> dict[str, dict]:
    """计算 S10 池的动量字段。

    prices: {6 位代码: 盘中现价} —— 仅当 LGDB 最新日K不是今天时才用它替换最后一根
    close（与脚本 load_klines 的实时价拼接规则一致；盘后 LGDB 已有当日收盘则不动）。

    返回 {code: {slope, rank, in_pool, atr14, kline_date, basis}}；取不到日K的标的
    slope/rank 为 None（fail-closed，不猜）。
    """
    today_str = (today or date.today()).isoformat()
    out: dict[str, dict] = {}
    slopes: dict[str, float] = {}
    for code in codes:
        rows = _fetch_rows(code)
        if not rows:
            out[code] = {"slope": None, "rank": None, "in_pool": False,
                         "atr14": None, "kline_date": None, "basis": "unavailable"}
            continue
        closes = [_num(r.get("close")) for r in rows]
        highs = [_num(r.get("high")) for r in rows]
        lows = [_num(r.get("low")) for r in rows]
        pct_chgs = [(_num(r.get("pct_chg")) if r.get("pct_chg") is not None else None) for r in rows]
        kline_date = _norm_date(rows[-1].get("date"))
        basis = "lgdb_daily"
        if kline_date != today_str:
            px = prices.get(code)
            if px:
                # 盘中 LGDB 只有到昨收；用现价替换最后一根 close，斜率才反映当日
                closes[-1] = float(px)
                basis = "lgdb_daily+realtime"
        adjusted = adjust_for_ex_dividend(closes, pct_chgs)
        slope = weighted_slope(adjusted)
        atr = atr14(highs, lows, closes)
        out[code] = {
            "slope": round(slope, 4) if slope is not None else None,
            "rank": None,
            "in_pool": False,
            "atr14": round(atr, 4) if atr is not None else None,
            "kline_date": kline_date,
            "basis": basis,
        }
        if slope is not None:
            slopes[code] = slope

    # 候选池：slope ≥ 门槛，按斜率降序排名（与脚本 candidates_raw 排序一致）
    ranked = sorted((c for c, s in slopes.items() if s >= SLOPE_MIN), key=lambda c: -slopes[c])
    for i, code in enumerate(ranked):
        out[code]["rank"] = i + 1
        out[code]["in_pool"] = True
    return out
