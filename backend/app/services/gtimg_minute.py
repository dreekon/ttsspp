"""腾讯 gtimg 分钟K拉取层 — TSP symbol → 官方口径 1 分钟 OHLC。

两个接口配合:
- mkline   : GET /appstock/app/kline/mkline?param={code},m1,,320
             → [datetime, open, close, high, low, volume(手), {}, chg]
             完整 OHLC, 原始价(未复权), 历史深度实测 320 根 ≈ 1.3 个交易日
- minute/query : GET /appstock/app/minute/query?code={code}
             → ["HHMM", close, 累计量(手), 累计额(元)]
             无 OHLC, 但累计额差分 = 每分钟成交额 (mkline 缺 amount, 由此处补)

单位契约 (2026-10-16 实测锁定, 与桥 v1.3.2 同规则):
- mkline volume: 688/689 科创板「股」, 其余股票与 ETF 全板块「手」
  (2026-11-08 对账: 688001/688698/689009 mkline 全天量 = 日K量 × 100;
   600519/000001/300750/301097/603629/605128 及 510300/159915/588000 等 ETF 均为 × 1)
  注意 688698 收盘根 1766 手 × 100 × close ≈ minute/query 额差 这一条旧实测
  不能用来推「全板块手」——它只证明该根的量级, 不证明板块口径。
- minute/query 累计量: 科创板 688/689 = 股, 其余 = 手 (qt 快照同源同规则)
- TSP 契约 = 手; amount = 元

代码映射 (TSP 内维护, 不依赖 LGDB):
- fuyao thscode 与 TSP symbol 同格式 (600519.SH, 同花顺系同源), 无需转换
- gtimg 需要 6 位裸码 + 交易所前缀 (sh/sz/bj), 规则同桥 _bare_to_gtimg:
  920xxx→bj / 900xxx→sh(沪B) / 5,6 开头→sh / 0,1,2,3 开头→sz / 4,8 开头→bj

历史深度边界: mkline 仅 ~1.3 天, 历史回补走 LGDB (2025-01-02 起), 不在本模块。
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

_MKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
_MINUTE_URL = "https://ifzq.gtimg.cn/appstock/app/minute/query"

# mkline 单次上限实测 320 根 (≈1.3 个交易日); 超出被静默截断
_MKLINE_MAX_BARS = 320
_TIMEOUT = (5.0, 15.0)

_SESSION = httpx.Client(
    headers={"User-Agent": "Mozilla/5.0 (tsp-addon)"},
    timeout=httpx.Timeout(5.0, read=15.0),
)


def tsp_symbol_to_gtimg(symbol: str) -> Optional[str]:
    """TSP symbol (600519.SH / sh600519 / 600519) → gtimg 代码 (sh600519)。

    规则与 lgdb-tsp-bridge _bare_to_gtimg 一致 (v1.3.4 北交所修正):
    920xxx→bj / 900xxx→sh(沪B) / 5,6 开头→sh / 0,1,2,3 开头→sz / 4,8 开头→bj。
    无法判定返回 None (调用方跳过, 不猜测)。
    """
    c = str(symbol).strip()
    if not c:
        return None
    if "." in c:
        num, _, ex = c.partition(".")
        ex = ex.upper()
        if ex in ("SH", "SZ", "BJ"):
            return ex.lower() + num
        c = num
    low = c.lower()
    if len(c) == 8 and low[:2] in ("sh", "sz", "bj"):
        return low
    if len(c) == 6 and c.isdigit():
        if c.startswith("920"):
            return "bj" + c
        if c.startswith("900"):
            return "sh" + c
        if c[0] in ("5", "6"):
            return "sh" + c
        if c[0] in ("0", "1", "2", "3"):
            return "sz" + c
        if c[0] in ("4", "8"):
            return "bj" + c
    return None


def _get_json(url: str, params: dict | None = None) -> Optional[dict]:
    try:
        r = _SESSION.get(url, params=params)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001 — 网络层失败统一返回 None, 调用方走兜底
        logger.debug("gtimg request failed %s: %s", url, e)
        return None


def _minute_qt_vol_to_hand(cum_vol: float, bare_code: str) -> float:
    """gtimg 成交量 → 手 (688/689 科创板=股, 其余=手; 与 qt 快照同源同规则)。

    mkline 与 minute/query 对科创板同为「股」口径 (2026-11-08 对账确认),
    两条链共用本函数; 其余板块两个接口都已是「手」, 原样返回。
    """
    if bare_code[:3] in ("688", "689"):
        return cum_vol / 100.0
    return cum_vol


def _mkline_date_to_dt(d: str) -> str:
    """mkline datetime 'YYYYMMDDHHMM' → 'YYYY-MM-DD HH:MM:00' (kline_minute 契约)。"""
    return f"{d[0:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}:00"


def _bare_code(gt: str) -> str:
    """gtimg 代码 (sh688001) → 6 位裸码。"""
    return gt[2:] if len(gt) == 8 and gt[:2] in ("sh", "sz", "bj") else gt


def fetch_mkline_ohlc(symbol: str, bars: int = _MKLINE_MAX_BARS) -> Optional[list[dict]]:
    """拉分钟 K (官方 OHLC + 手口径, 原始价)。

    返回 [{symbol, datetime, open, high, low, close, volume, amount=0.0, source}...]，
    失败返回 None (区别于空列表=成功但无数据)。
    """
    gt = tsp_symbol_to_gtimg(symbol)
    if gt is None:
        return None
    data = _get_json(_MKLINE_URL, {"param": f"{gt},m1,,{min(bars, _MKLINE_MAX_BARS)}"})
    if not data or data.get("code") != 0:
        return None
    node = (data.get("data") or {}).get(gt) or {}
    rows = node.get("m1") or node.get("mkline") or []
    bare = _bare_code(gt)
    out: list[dict[str, Any]] = []
    for bar in rows:
        # bar: [datetime, open, close, high, low, volume, {}, chg]
        try:
            out.append({
                "symbol": symbol,
                "datetime": _mkline_date_to_dt(bar[0]),
                "open": float(bar[1]),
                "close": float(bar[2]),
                "high": float(bar[3]),
                "low": float(bar[4]),
                "volume": _minute_qt_vol_to_hand(float(bar[5]), bare),
                "amount": 0.0,  # mkline 无分钟额, 由 fetch_minute_amounts 差分补
                "source": "gtimg",
            })
        except (IndexError, ValueError, TypeError):
            continue
    return out


def fetch_minute_amounts(symbol: str) -> Optional[dict[str, float]]:
    """minute/query 累计额差分 → {'YYYY-MM-DD HH:MM:00': 分钟成交额}。

    失败返回 None。累计额口径实测: 元; 差分 = 每分钟成交额
    (600519 收盘根验证: 差分 231,870,498 ≈ vol×100×close 231,870,502)。

    **累计额回退不得当作单分钟成交额**(2026-11-10 修)。
    minute/query 的累计额理论上单调不减, 但实测会因源端撮合/快照修正出现末位回退:
    562970.SH @ 2026-11-10 11:29 累计 32,554,930.30 → 11:30 累计 32,554,913.00。
    旧实现把"回退"当成跨日重置, 直接把**整日累计额**写成该分钟成交额, 于是 11:30
    那根变成 3,255 万; `_aggregate_minute_to_daily` 再求和, 日K 金额被放大两个数量级。

    正确做法: 回退时该分钟差分记 0(无法从累计值反推真实单分钟额), 并以回退后的
    新累计值继续作为后续差分基准, 避免误差累积。
    """
    gt = tsp_symbol_to_gtimg(symbol)
    if gt is None:
        return None
    data = _get_json(_MINUTE_URL, {"code": gt})
    if not data or data.get("code") != 0:
        return None
    node = ((data.get("data") or {}).get(gt) or {}).get("data") or {}
    rows = node.get("data") or []
    if not rows:
        return None
    # 行: "HHMM close cum_vol cum_amt"; 累计额单调不减, 首根额即自身
    out: dict[str, float] = {}
    prev_amt = 0.0
    prev_min = None
    day = node.get("date") or ""
    if len(day) == 8:
        day = f"{day[0:4]}-{day[4:6]}-{day[6:8]}"
    for row in rows:
        parts = str(row).split()
        if len(parts) < 4:
            continue
        hhmm, cum_amt = parts[0], float(parts[3])
        if prev_min is None:
            delta = cum_amt
        elif cum_amt >= prev_amt:
            delta = cum_amt - prev_amt
        else:
            # 累计额回退: 该分钟额不可知, 记 0; 基准跟到新累计值。
            logger.warning(
                "gtimg 累计额回退 %s %s: %.2f → %.2f, 该分钟额记 0",
                symbol, hhmm, prev_amt, cum_amt,
            )
            delta = 0.0
        # HHMM → 当日分钟标签 (0930 → 09:30:00)
        minute = f"{hhmm[0:2]}:{hhmm[2:4]}:00"
        out[f"{day} {minute}"] = max(delta, 0.0)
        prev_amt = cum_amt
        prev_min = hhmm
    return out


def fetch_minute_bars_with_amount(symbol: str, bars: int = _MKLINE_MAX_BARS) -> Optional[list[dict]]:
    """mkline OHLC + minute/query 额差分合并 → 完整契约行。

    amount 匹配不上 (接口时间窗错位) 的行保持 0.0, 不猜测。
    """
    ohlc = fetch_mkline_ohlc(symbol, bars)
    if ohlc is None:
        return None
    amounts = fetch_minute_amounts(symbol)
    if amounts:
        for row in ohlc:
            amt = amounts.get(row["datetime"])
            if amt is not None:
                row["amount"] = amt
    return ohlc
