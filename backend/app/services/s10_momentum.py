"""S10 动量口径 — 15 日加权斜率 / ATR14 / 候选池排名。

**与 `scripts/trading/scripts/s10_live_signal.py` 同一套公式与参数**（该脚本是 14:50
实盘信号的唯一权威口径）。页面只做只读展示，不参与交易决策；参数若要改，必须先改
交易脚本并重跑回测，再同步本文件的常量。

数据源 = **本地 `kline_etf_daily` 优先，LGDB `日k`（LGDB 直连）兜底**。

历史背景：早期本地表对 LOF（501225/160723）近几年长期缺分区，故只读 LGDB。该缺陷
已在 LOF 回补（`load_index(max_age_days=1)` 修复 + 95 只 LOF 补进维表）后消失，实测
最近 60 个分区 160723 缺 0 天、501225 缺 1 天（2026-10-21）、159915/588000 缺 0 天。

降级理由：LGDB 每月有数次数十秒级断连（`ConnectTimeoutError`），直连会让整块动量
面板不可用。改为本地优先后，仅当本地缺当日或序列不足时回落到 LGDB。

口径差异：本地表无 `pct_chg` 列，除息修正所需的涨跌幅由相邻 `close` 反推；该修正
只在 `pct_chg < -15%`（拆分/大比例分红）时触发，与 ETF 复权因子口径等价。
`basis` 字段标出本次实际数据来源，前端可据此判断可信度。
"""
from __future__ import annotations

import logging
import math
import time
from datetime import date, datetime, timedelta

import httpx

from app.services.lgdb_endpoint import LGDB_URL
from app.services.symbol_codec import symbol_from_bare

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

_CACHE_TTL = 600.0       # 日K 历史盘后才会变，10 分钟缓存足够（页面 30s 轮询）
_CACHE: dict[str, tuple[float, list[dict]]] = {}

# 本地 kline_etf_daily 读取窗口：往回取 180 自然日（覆盖节假日/长假，确保 ≥ KLINE_LIMIT 根）
_LOCAL_LOOKBACK_DAYS = 180
# 本地最后一根日K 距今超过该天数 → 视为本地停更，回落 LGDB
_LOCAL_STALE_DAYS = 7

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


# ── 本地日K 读取（首选数据源，失败才回落 LGDB）────────────────────────
def _symbol_of(code: str) -> str:
    """6 位代码 → 带交易所后缀的 symbol（走 `symbol_codec` 的唯一判据）。

    这里原先自带一份后缀规则，把沪市 `"569"` 判在北交所之前 —— 对 `920xxx` 属侥幸
    未出错（920 不在 "569" 里），但与统一判据顺序相反，正是 2026-10-29 事故的写法。
    """
    sym = symbol_from_bare(code)
    # 非 6 位数字：S10 池里不应出现，保底沿用原行为（.SZ）
    return sym if sym is not None else f"{str(code).strip()}.SZ"


def _rows_from_local(code: str, repo, today: date | None = None) -> list[dict] | None:
    """本地 `kline_etf_daily` → 同构日K行（升序，最近 KLINE_LIMIT 根）。

    返回 None 表示本地不可用（无 repo / 无该标的 / 序列不足或已过旧），由调用方
    回落 LGDB。不做缓存：repo 侧已有分区级缓存，这里再缓存反而会在盘后更新后读到旧值。

    新鲜度判定：最后一根必须落在最近 `_LOCAL_STALE_DAYS` 个自然日内，否则视为停更
    （例如回补任务挂了），交回 LGDB 兜底 —— 宁可慢一点，也不给过期的动量数值。

    完整性判定：末尾 SLOPE_PERIOD 根内若缺任一交易日，回落 LGDB。本地 enriched 分区
    存在已知单日空洞（2026-10-20~10-23 四个分区被股票数据污染后重算丢行，160723/501225
    在 10-22 缺失），缺一天会让末尾窗口整体错位、斜率偏移约 0.1 —— 这种时候宁可用 LGDB
    的一手历史，也不拿错位的序列算斜率。
    """
    if repo is None:
        return None
    end = today or date.today()
    start = end - timedelta(days=_LOCAL_LOOKBACK_DAYS)
    try:
        df = repo.get_daily_asset("etf", _symbol_of(code), start, end,
                                  columns=["date", "close", "high", "low"])
    except Exception as e:  # noqa: BLE001
        logger.debug("S10 动量: 本地日K读取异常 %s: %s", code, e)
        return None
    if df is None or getattr(df, "is_empty", lambda: True)():
        return None
    try:
        rows = df.sort("date").tail(KLINE_LIMIT).to_dicts()
    except Exception as e:  # noqa: BLE001
        logger.debug("S10 动量: 本地日K转换异常 %s: %s", code, e)
        return None
    rows = [r for r in rows if r.get("close") is not None]
    if len(rows) < SLOPE_PERIOD + 1:
        return None
    last = _to_date(rows[-1].get("date"))
    if last is None or (end - last).days > _LOCAL_STALE_DAYS:
        return None
    # 完整性：末尾窗口内缺交易日 → 本地不可靠，回落 LGDB
    window = [_to_date(r.get("date")) for r in rows[-SLOPE_PERIOD:]]
    if any(d is None for d in window) or not _is_contiguous(window):  # type: ignore[arg-type]
        logger.debug("S10 动量: 本地日K %s 末尾窗口存在缺日，回落 LGDB", code)
        return None
    # 本地表无 pct_chg：按相邻 close 反推涨跌幅，供 adjust_for_ex_dividend 识别拆分断崖
    out: list[dict] = []
    prev: float | None = None
    for r in rows:
        close = _num(r.get("close"))
        pct = None if not prev else (close / prev - 1.0) * 100.0
        out.append({
            "date": _norm_date(r.get("date")),
            "close": close,
            "high": _num(r.get("high")),
            "low": _num(r.get("low")),
            "pct_chg": pct,
        })
        prev = close
    return out


def _is_contiguous(days: list[date]) -> bool:
    """days（升序）内是否**没有缺失交易日**。

    只用交易日历判断：日历不可用时退化为「间隔 ≤ 4 自然日」（覆盖周末 + 单日休市），
    宁可放过一次长假误判，也不因为日历故障把整个本地源关掉。
    """
    if len(days) < 2:
        return False
    gaps = [(days[i] - days[i - 1]).days for i in range(1, len(days))]
    try:
        from app.services.data_integrity import _trading_calendar

        cal = _trading_calendar()
    except Exception:  # noqa: BLE001
        cal = None
    if cal:
        for i in range(1, len(days)):
            d = days[i - 1] + timedelta(days=1)
            while d < days[i]:
                if d in cal:
                    return False
                d += timedelta(days=1)
        return True
    return all(g <= 4 for g in gaps)


def _to_date(v) -> date | None:
    """parquet Date / 字符串 / 8 位数字 → date。"""
    if isinstance(v, date):
        return v
    if isinstance(v, datetime):
        return v.date()
    s = str(v or "")
    if len(s) == 8 and s.isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


# ── LGDB 日K 读取（兜底数据源，带重试 + 进程内缓存）────────────────────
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
            today: date | None = None, repo=None) -> dict[str, dict]:
    """计算 S10 池的动量字段。

    prices: {6 位代码: 盘中现价} —— 仅当最新日K不是今天时才用它替换最后一根 close
    （与脚本 load_klines 的实时价拼接规则一致；盘后已有当日收盘则不动）。

    repo: KlineRepository。传入时优先读本地 `kline_etf_daily`，本地缺数据/停更才回落
    LGDB；不传（或本地都取不到）时保持原有 LGDB 直连行为。

    返回 {code: {slope, rank, in_pool, atr14, kline_date, basis}}；basis 取值
    `local_daily` / `local_daily+realtime` / `lgdb_daily` / `lgdb_daily+realtime` /
    `unavailable`。取不到日K的标的 slope/rank 为 None（fail-closed，不猜）。
    """
    today_str = (today or date.today()).isoformat()
    out: dict[str, dict] = {}
    slopes: dict[str, float] = {}
    for code in codes:
        rows = _rows_from_local(code, repo, today)
        src = "local_daily"
        if not rows:
            rows = _fetch_rows(code)
            src = "lgdb_daily"
        if not rows:
            out[code] = {"slope": None, "rank": None, "in_pool": False,
                         "atr14": None, "kline_date": None, "basis": "unavailable"}
            continue
        closes = [_num(r.get("close")) for r in rows]
        highs = [_num(r.get("high")) for r in rows]
        lows = [_num(r.get("low")) for r in rows]
        pct_chgs = [(_num(r.get("pct_chg")) if r.get("pct_chg") is not None else None) for r in rows]
        kline_date = _norm_date(rows[-1].get("date"))
        basis = src
        if kline_date != today_str:
            px = prices.get(code)
            if px:
                # 盘中本地/LGDB 都只有到昨收；用现价替换最后一根 close，斜率才反映当日
                closes[-1] = float(px)
                basis = f"{src}+realtime"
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
