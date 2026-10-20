#!/usr/bin/env python3
"""
交易系统共用模块 - 数据抓取 + 持仓联动 + 匹配ETF + M3策略引擎
供 09:30 / 11:30 / 14:30 / 16:00 四时点脚本共同使用

统一M3引擎入口：
  - compute_m3_momentum()    — 单只ETF动量计算（核心）
  - calc_m3_signal()         — 全池信号决策（返回 M3Signal dataclass）
  - calc_momentums()         — 策略池动量批量计算（返回 dict）
  - get_m3_holdings()        — M3策略持仓读取
  - calc_risk()              — 持仓风控计算
"""
import logging
import requests
import os
import re
import math
import sys
import json
import lgdb_reader as lgdb
from config import setup_logging

LOG_DIR = os.path.expanduser("~/doc/audit")
log = logging.getLogger(__name__)
from datetime import datetime, timedelta, date
from dataclasses import dataclass, field
from bs4 import BeautifulSoup

from config import settings

# 同花顺接口走 SOCKS5 代理（防墙）
from proxy_utils import proxied_session

# 网络请求重试 + 超时验证
from retry_utils import requests_get as _retry_get, safe_get as _safe_get

# 新浪日K线API（scale=240）───
SINA_DAILY = "http://quotes.sina.com.cn/cn/api/json_v2.php/CN_MarketData.getKLineData"
_INDEX_KLINE_CACHE = {}


def _date_to_int(d):
    """'YYYY-MM-DD' → 20260805 (远程 daily_kline/v_user_holdings/v_user_trades 日期为 INTEGER)"""
    if d is None:
        return None
    if isinstance(d, int):
        return d
    return int(str(d).replace("-", ""))


def _lgdb_norm_date(value):
    """LGDB 资金流水/板块日期统一为 YYYYMMDD 可比较字符串。"""
    if value is None:
        return ""
    text = str(value)
    if len(text) == 8 and text.isdigit():
        return text
    return text.replace("-", "")


def _lgdb_format_date(value):
    text = _lgdb_norm_date(value)
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _lgdb_ledger_rows():
    data = lgdb.vals(lgdb.TABLE_LEDGER)
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict)]


def _lgdb_latest_cash_balance():
    """取资金流水最新一笔（seq 越小越新）的 cash_balance。"""
    rows = _lgdb_ledger_rows()
    if not rows:
        return 0.0
    latest = min(rows, key=lambda r: int(r.get("seq") or r.get("rowid") or 0))
    value = latest.get("cash_balance")
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


# ═══════════════════════════════════════════
# 统一M3信号 dataclass
# ═══════════════════════════════════════════

@dataclass
class M3Signal:
    top1_code: str = ""
    top1_momentum: float = 0.0
    neg_ratio: float = 0.0
    action: str = "HOLD"  # BUY / HOLD / HOLD_EMPTY / SWITCH
    reason: str = ""
    market_state: str = "mixed"
    rankings: list = field(default_factory=list)


# ═══════════════════════════════════════════
# ETF代码 → 腾讯API前缀
# ═══════════════════════════════════════════

def _api_code(code):
    """ETF代码转腾讯API前缀"""
    return f"sh{code}" if code.startswith(("5", "6")) else f"sz{code}"


# ═══════════════════════════════════════════
# 新浪指数K线
# ═══════════════════════════════════════════

def fetch_index_daily(sina_code):
    """拉取新浪指数日K线（400条，~1.5年），缓存复用"""
    if sina_code in _INDEX_KLINE_CACHE:
        return _INDEX_KLINE_CACHE[sina_code]
    url = f"{SINA_DAILY}?symbol={sina_code}&scale=240&ma=no&datalen=400"
    resp_text = _safe_get(url, timeout=15)
    if resp_text is None:
        log.warning("[SINA DAILY FAIL] %s: safe_get returned None", sina_code)
        return []
    try:
        data = json.loads(resp_text)
        if not data:
            return []
        klines = [(d["day"][:10], float(d["close"])) for d in data if float(d["close"]) > 0]
        _INDEX_KLINE_CACHE[sina_code] = klines
        return klines
    except Exception as e:
        log.warning("[SINA DAILY PARSE FAIL] %s: %s", sina_code, e)
        return []


# ═══════════════════════════════════════════
# 动量计算核心
# ═══════════════════════════════════════════

def calc_momentum_from_prices(closes, window=20):
    """R²×斜率动量计算"""
    prices = [p for p in closes[-window:] if p is not None and p > 0]
    if len(prices) < window:
        return 0.0
    lp = [math.log(p) for p in prices]
    n = len(lp)
    if n < 3:
        return 0.0
    x = list(range(1, n + 1))
    mx, my = sum(x) / n, sum(lp) / n
    ss_xy = sum((xi - mx) * (yi - my) for xi, yi in zip(x, lp))
    ss_xx = sum((xi - mx) ** 2 for xi in x)
    ss_yy = sum((yi - my) ** 2 for yi in lp)
    if ss_xx == 0 or ss_yy == 0:
        return 0.0
    return (ss_xy / ss_xx) * (ss_xy ** 2 / (ss_xx * ss_yy))


def _compute_m3_momentum_lgdb(code, window=20, live_prices=None, on_date=None):
    """M3动量读库层：etf_index_map/日k 全部走 LGDB。"""
    row = lgdb.fetch_etf_index_map().get(code) or {}
    data_ok = int(row.get("data_available") or 0) > 0
    if row and data_ok and row.get("sina_code"):
        klines = fetch_index_daily(row["sina_code"])
        if len(klines) < window:
            return 0.0, False
        closes = [k[1] for k in klines]
        if live_prices and code in live_prices:
            real_price = live_prices[code]
            last_index_close = klines[-1][1]
            if last_index_close > 0:
                scale = real_price / last_index_close
                closes = [c * scale for c in closes[:-1]] + [real_price]
        mom = calc_momentum_from_prices(closes, window)
        return mom, True

    start = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")
    if on_date:
        rows = lgdb.fetch_kline_rows(code, end=on_date)
    else:
        rows = lgdb.fetch_kline_rows(code, start=start)
    if len(rows) < window:
        return 0.0, False
    closes = [float(r.get("close") or 0) for r in rows[-window:]]
    if live_prices and code in live_prices:
        closes[-1] = live_prices[code]
    mom = calc_momentum_from_prices(closes, window)
    return mom, True


def compute_m3_momentum(conn, code, window=20, live_prices=None, on_date=None):
    """
    计算单只ETF的M3动量（R²×斜率，基于行业指数 + ETF K线回退）
    返回 (momentum, success) 或 (0.0, False)
    """
    if getattr(conn, "lgdb_read", False) or conn is None:
        return _compute_m3_momentum_lgdb(
            code, window=window, live_prices=live_prices, on_date=on_date
        )

    # 读取 etf_index_map
    row = conn.execute(
        "SELECT sina_code, data_available FROM etf_index_map WHERE etf_code=?",
        (code,)
    ).fetchone()
    start = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")

    if row and row[1] and row[0]:
        # 有行业指数 → 用指数日K线
        klines = fetch_index_daily(row[0])
        if len(klines) < window:
            return 0.0, False
        closes = [k[1] for k in klines]
        if live_prices and code in live_prices:
            real_price = live_prices[code]
            last_index_close = klines[-1][1]
            if last_index_close > 0:
                scale = real_price / last_index_close
                closes = [c * scale for c in closes[:-1]] + [real_price]
        mom = calc_momentum_from_prices(closes, window)
        return mom, True
    else:
        # 无行业指数（跨境/特殊）→ 保留原ETF K线逻辑（远程 daily_kline）
        if on_date:
            rows = conn.execute(
                "SELECT date, close FROM daily_kline WHERE code=? AND date<=? ORDER BY date DESC LIMIT ?",
                (code, _date_to_int(on_date), window + 5),
            ).fetchall()
            if len(rows) < window:
                return 0.0, False
            rows.reverse()
            closes = [r[1] for r in rows[-window:]]
        else:
            rows = conn.execute(
                "SELECT date, close FROM daily_kline WHERE code=? AND date>=? ORDER BY date",
                (code, _date_to_int(start)),
            ).fetchall()
            if len(rows) < window:
                return 0.0, False
            closes = [r[1] for r in rows]
        if live_prices and code in live_prices:
            closes[-1] = live_prices[code]
        mom = calc_momentum_from_prices(closes, window)
        return mom, True


# ═══════════════════════════════════════════
# M3信号决策
# ═══════════════════════════════════════════

def calc_m3_signal(conn, on_date, use_live_prices=None,
                   etf_codes=None, etf_names=None, window=20,
                   holdings=None):
    """
    计算某一天的M3信号（基于行业指数），持仓感知版

    参数:
        holdings: list[dict] — 当前M3持仓列表，每项含 code/name/qty/cost/price/buy_date
                  若传入，信号会考虑当前持仓（SWITCH/HOLD判断）
                  若为None，返回纯动量信号（无持仓感知）

    返回 M3Signal dataclass（若数据不足返回含 error 的 dict）
    """
    if etf_codes is None:
        etf_codes = settings.ETF_POOL  # 策略池，不是全量池
    if etf_names is None:
        etf_names = settings.ETF_NAMES

    momentum_results = {}
    for code in etf_codes:
        mom, ok = compute_m3_momentum(conn, code, window, use_live_prices, on_date)
        if ok:
            momentum_results[code] = mom
    if not momentum_results:
        return {"error": "no_data"}

    ranked = sorted(momentum_results.items(), key=lambda x: -x[1])
    top1_code, top1_mom = ranked[0]

    neg = sum(1 for v in momentum_results.values() if v <= 0)
    neg_ratio = neg / len(momentum_results)
    mkt = "weak" if neg_ratio > 0.7 else ("mixed" if neg_ratio > 0.5 else "strong")

    # 找出当前M3持仓（如果有）
    m3_holding = None
    if holdings:
        m3_holding = next((h for h in holdings if h.get("code") in etf_codes), None)

    # ── 信号决策（持仓感知） ──
    if top1_mom <= 0:
        action = "HOLD_EMPTY"
        reason = f"第1名{etf_names.get(top1_code, top1_code)}动量≤0，全场空"
    elif mkt == "weak" and m3_holding is None:
        action = "HOLD_EMPTY"
        reason = f"弱市(负动量{neg_ratio:.0%})，不建新仓"
    elif m3_holding and m3_holding["code"] == top1_code:
        action = "HOLD"
        reason = f"持仓{etf_names.get(top1_code, top1_code)}排名第1，持有"
    elif m3_holding and m3_holding["code"] != top1_code:
        old_rank = next((i+1 for i, (c, _) in enumerate(ranked) if c == m3_holding["code"]), None)
        gap = 999
        if len(ranked) > 1:
            gap = (ranked[0][1] - ranked[1][1]) / max(abs(ranked[1][1]), 0.0001)
        if gap < 0.15 and old_rank and old_rank <= 3:
            action = "HOLD"
            reason = f"持仓{etf_names.get(m3_holding['code'], m3_holding['code'])}第{old_rank}与第1差距{gap*100:.0f}%<15%，观望"
        else:
            action = "SWITCH"
            reason = f"持仓{etf_names.get(m3_holding['code'], m3_holding['code'])}第{old_rank}→第1{etf_names.get(top1_code, top1_code)}"
    elif m3_holding is None:
        # 空仓，第1名动量>0
        gap = 999
        if len(ranked) > 1:
            gap = (ranked[0][1] - ranked[1][1]) / max(abs(ranked[1][1]), 0.0001)
        if gap < 0.15:
            action = "HOLD"
            reason = f"第1{etf_names.get(top1_code, top1_code)}与第2差距{gap*100:.0f}%<15%，观望"
        else:
            action = "BUY"
            reason = f"空仓，买入第1名{etf_names.get(top1_code, top1_code)}"
    else:
        # 有持仓但在弱市——hold不动
        action = "HOLD"
        reason = f"弱市，持仓{etf_names.get(m3_holding['code'], m3_holding['code'])}不动"

    return M3Signal(
        top1_code=top1_code,
        top1_momentum=round(top1_mom, 6),
        neg_ratio=round(neg_ratio, 4),
        action=action,
        reason=reason,
        market_state=mkt,
        rankings=[(c, round(m, 6)) for c, m in ranked[:5]],
    )


def calc_momentums(conn, live_prices=None, etf_codes=None, window=None):
    """
    计算M3动量（基于行业指数，跨境/特殊ETF保留原ETF K线逻辑）
    live_prices: {etf_code: price} 实时价，用于替换今日收盘价
    """
    if etf_codes is None:
        etf_codes = settings.ETF_POOL
    if window is None:
        window = settings.MOMENTUM_WINDOWS['default']

    result = {}
    for code in etf_codes:
        mom, ok = compute_m3_momentum(conn, code, window, live_prices)
        if ok:
            result[code] = mom
    return result


# ═══════════════════════════════════════════
# M3持仓读取 & 风控
# ═══════════════════════════════════════════

def get_m3_holdings(etf_codes=None):
    """读取M3策略持仓（LGDB 资金流水恢复当前持仓并推导成本）"""
    if etf_codes is None:
        etf_codes = set(settings.ETF_POOL)

    current = lgdb.fetch_current_holdings(etf_codes)
    if not current:
        return []

    report_by_code = {
        row[0]: row
        for row in lgdb.fetch_holdings_for_report()
        if row[0] in etf_codes
    }
    ledger = _lgdb_ledger_rows()
    result = []
    for code in sorted(current):
        holding = current[code]
        report = report_by_code.get(code)
        cost = float(report[3]) if report is not None else float(holding.get("price") or 0)
        hold_date = _lgdb_norm_date(holding.get("date"))
        buy_dates = [
            _lgdb_norm_date(row.get("date"))
            for row in ledger
            if str(row.get("code") or "") == code
            and "买入" in str(row.get("action") or "")
            and _lgdb_norm_date(row.get("date")) <= hold_date
        ]
        buy_date = max(buy_dates) if buy_dates else None
        result.append({
            "code": code,
            "name": holding.get("name") or code,
            "qty": holding.get("qty") or 0,
            "cost": cost,
            "price": holding.get("price") or 0,
            "peak": cost or holding.get("price") or 0,
            "stop": None,
            "buy_date": _lgdb_format_date(buy_date) if buy_date else None,
        })
    return result


def calc_mobile_stop(cost, peak, pnl_pct):
    """移动止损价计算"""
    rules = settings.RISK_PARAMS["mobile_stop_rules"]
    for rule in rules:
        if pnl_pct < rule["profit_threshold"]:
            fn_key = rule["description"]
            if "成本价 * 0.92" in fn_key:
                return round(cost * (1 + settings.RISK_PARAMS["fixed_stop"]), 3)
            elif "成本价" == fn_key.strip() or fn_key == "成本价":
                return round(cost, 3)
            elif "最高价 * 0.90" in fn_key:
                return round(peak * 0.90, 3)
            elif "最高价 * 0.85" in fn_key:
                return round(peak * 0.85, 3)
            return round(cost * 0.85, 3)
    return round(cost * 0.85, 3)


def calc_risk(holding, current_price, buy_date):
    """M3持仓风控计算"""
    rp = settings.RISK_PARAMS
    cost = holding["cost"]
    peak = max(holding.get("peak", 0) or 0, current_price)
    pnl_pct = (current_price - cost) / cost
    dd = (current_price - peak) / peak if peak > 0 else 0
    fixed_stop_price = round(cost * (1 + rp["fixed_stop"]), 3)
    mobile_stop_price = calc_mobile_stop(cost, peak, pnl_pct)
    trim_signal = None
    if dd <= -rp["dd_trim"][2]:
        trim_signal = "清仓"
    elif dd <= -rp["dd_trim"][1]:
        trim_signal = "卖1/3"
    elif dd <= -rp["dd_trim"][0]:
        trim_signal = "卖1/3"
    days_held = 0
    if buy_date:
        try:
            bd = datetime.strptime(buy_date, "%Y-%m-%d")
            days_held = (datetime.now() - bd).days
        except ValueError:
            log.exception('calc_risk: 日期解析失败 buy_date=%s', buy_date)
            pass
    can_add = False
    add_reason = ""
    if days_held >= rp["verify_days"]:
        add_reason = f"买入后{days_held}天"
        can_add = current_price >= cost
    return {
        "cost": cost, "current": current_price, "peak": peak,
        "pnl_pct": round(pnl_pct * 100, 2), "dd": round(dd * 100, 2),
        "fixed_stop": fixed_stop_price, "mobile_stop": mobile_stop_price,
        "trim": trim_signal, "days_held": days_held,
        "can_add": can_add, "add_detail": add_reason,
    }


# ═══════════════════════════════════════════
# 腾讯批量实时行情
# ═══════════════════════════════════════════

def fetch_live_prices(codes=None):
    """腾讯批量实时行情 → {code: price} + names"""
    if codes is None:
        return {"error": "no codes"}

    batch = ",".join(_api_code(c) for c in codes)
    try:
        text = _retry_get(f"https://qt.gtimg.cn/q={batch}", timeout=15, retries=3)
        if text is None:
            return {"error": "empty response"}
    except Exception as e:
        return {"error": str(e)}
    prices, names = {}, {}
    for line in text.split(";"):
        if "=" not in line or not line.strip():
            continue
        parts = line.split("~")
        if len(parts) < 40:
            continue
        code = parts[2]
        try:
            price = float(parts[3])
        except (ValueError, TypeError):
            continue
        if code and price > 0:
            prices[code] = price
            names[code] = parts[1]
    return {"prices": prices, "names": names, "count": len(prices)}


# ─── 板块 → ETF 快速映射（用户能买的普通账户ETF）───
SECTOR_TO_ETF = {
    # 医药
    '医药商业': ('512170', '医疗ETF', '医药'),
    '生物制品': ('159992', '创新药ETF', '医药'),
    '化学制药': ('159992', '创新药ETF', '医药'),
    '中药': ('159647', '中药ETF', '医药'),
    '医疗服务': ('512170', '医疗ETF', '医药'),
    '医疗器械': ('512170', '医疗ETF', '医药'),
    # 科技
    '半导体': ('512480', '半导体ETF', '科技'),
    '芯片': ('512480', '半导体ETF', '科技'),
    'IT服务': ('515230', '软件ETF', '科技'),
    '软件开发': ('515230', '软件ETF', '科技'),
    '计算机设备': ('515230', '软件ETF', '科技'),
    '通信服务': ('515880', '通信ETF', '科技'),
    '消费电子': ('159732', '消费电子ETF', '科技'),
    '游戏': ('159869', '游戏ETF', '科技'),
    # 金融
    '证券': ('512880', '证券ETF', '金融'),
    '银行': ('512800', '银行ETF', '金融'),
    '保险': ('512070', '保险ETF', '金融'),
    # 周期
    '煤炭开采加工': ('515220', '煤炭ETF', '周期'),
    '油气开采及服务': ('561960', '油气ETF', '周期'),
    '有色金属': ('512400', '有色ETF', '周期'),
    '贵金属': ('518880', '黄金ETF', '周期'),
    '稀土': ('516150', '稀土ETF', '周期'),
    # 特色/热点
    '旅游及酒店': ('159766', '旅游ETF', '消费'),
    '化学制药': ('159992', '创新药ETF', '医药'),
    '生物医药': ('159992', '创新药ETF', '医药'),
    '养殖业': ('516670', '畜牧养殖ETF', '农业'),
    '汽车零部件': ('515250', '智能汽车ETF', '制造'),
    '电机': ('515250', '智能汽车ETF', '制造'),
    '自动化设备': ('562500', '机器人ETF', '制造'),
    '军工装备': ('512660', '军工ETF', '军工'),
    '军工电子': ('512660', '军工ETF', '军工'),
    '光伏': ('515790', '光伏ETF', '新能源'),
    '风电设备': ('516160', '新能源ETF', '新能源'),
    '文化传媒': ('512980', '传媒ETF', '消费'),
}

# ─── 用户的历史成功领域 ───
SUCCESS_DOMAINS = {
    '机器人': ('卧龙电驱', 6502),
    '人形机器人': ('雷赛智能', 1581),
    '锂电池': ('天赐材料', 5064),
    'AI硬件': ('英维克', 4114),
    '光模块': ('中兴通讯', 3136),
    'AI算力': ('工业富联', 2276),
    '光刻胶': ('彤程新材', 3612),
    '稀土': ('北方稀土', 814),
    '半导体': ('沃格光电', 2027),
    '军工': ('航天彩虹', 1620),
}


def get_realtime(code):
    """腾讯实时价 - 支持ETF/指数/个股"""
    # 腾讯API前缀: sh=沪, sz=深
    # 沪: 5(ETF), 6(A股), 9(指数)
    # 深: 0(A股), 1(ETF/指数), 2(中小板), 3(创业板)
    prefix = "sh" if code.startswith(('5','6','9')) else "sz"
    # 特例
    if code == '000001':
        prefix = 'sh'  # 沪指
    elif code == '399001':
        prefix = 'sz'
    try:
        text = _retry_get(f"http://qt.gtimg.cn/q={prefix}{code}", timeout=10, retries=3)
        if text is None:
            return None
        p = text.split("~")
        if len(p) > 45:
            return {
                'name': p[1], 'cur': float(p[3]) if p[3] else 0,
                'prev': float(p[4]) if p[4] else 0,
                'chg_pct': float(p[32]) if p[32] else 0,
                'high': float(p[33]) if p[33] else 0,
                'low': float(p[34]) if p[34] else 0,
                'open': float(p[5]) if p[5] else 0,
                'amount': float(p[37]) if p[37] else 0,
                'turnover': float(p[38]) if p[38] else 0,
                'ts': p[30],
            }
    except Exception:
        log.exception('get_current_price failed')
        pass
    return None


def _get_ths_cookie():
    """获取同花顺cookie（绕过反爬）"""
    import hashlib, time
    t = int(time.time() * 1000)
    v_pi = hashlib.md5(str(t).encode()).hexdigest()
    return f"v_pi={v_pi}; v_at=1"


_sectors_cache = {'ts': 0, 'data': []}


def get_sectors_realtime():
    """抓同花顺盘中板块实时排行（含反爬对抗+60秒缓存+DB fallback）"""
    import time
    now = time.time()
    # 60秒缓存
    if _sectors_cache['data'] and now - _sectors_cache['ts'] < 60:
        return _sectors_cache['data']
    try:
        session = proxied_session()
        # 先访问首页拿真cookie
        session.get("http://q.10jqka.com.cn/thshy/",
                    headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'},
                    timeout=8)
        time.sleep(0.5)
        r = session.get(
            "http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/1/ajax/1/",
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Referer': 'http://q.10jqka.com.cn/thshy/',
                'X-Requested-With': 'XMLHttpRequest',
                'Cookie': _get_ths_cookie(),
            },
            timeout=10
        )
        r.encoding = 'gbk'
        soup = BeautifulSoup(r.text, 'html.parser')
        rows = soup.select('tbody tr')
        result = []
        for row in rows:
            cells = row.select('td')
            if len(cells) >= 9:
                idx = cells[0].get_text(strip=True)
                name_a = cells[1].find('a')
                name = name_a.get_text(strip=True) if name_a else cells[1].get_text(strip=True)
                try:
                    pct = float(cells[2].get_text(strip=True))
                    vol = cells[3].get_text(strip=True)
                    amount = cells[4].get_text(strip=True)
                    capital = cells[5].get_text(strip=True)
                    up = cells[6].get_text(strip=True)
                    down = cells[7].get_text(strip=True)
                    result.append({
                        'rank': int(idx), 'name': name, 'pct': pct,
                        'volume': vol, 'amount': amount,
                        'capital_in': capital, 'up': up, 'down': down
                    })
                except Exception:
                        log.exception('get_sectors_realtime: failed to parse row')
                        pass
        if result:
            _sectors_cache['ts'] = now
            _sectors_cache['data'] = result
            return result
        return _fallback_sectors_from_db()
    except Exception as e:
        db_data = _fallback_sectors_from_db()
        if db_data:
            _sectors_cache['ts'] = now
            _sectors_cache['data'] = db_data
            return db_data
        return _sectors_cache.get('data', [])


def _fallback_sectors_from_db():
    """从 LGDB 每日板块读最近板块数据作为实时源替代。"""
    try:
        dates = lgdb.fetch_recent_dates(
            lgdb.TABLE_SECTOR,
            "%Y-%m-%d",
            limit=1,
            lookback_days=45,
        )
        if not dates:
            return []
        data = lgdb.vals(lgdb.TABLE_SECTOR, dates[0])
        rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        rows.sort(key=lambda r: float(r.get("change_pct") or 0), reverse=True)
        if not rows:
            return []
        result = []
        for i, r in enumerate(rows):
            amount = r.get("amount")
            result.append({
                'rank': i + 1,
                'name': r.get("sector_name") or "",
                'pct': float(r.get("change_pct") or 0),
                'capital_in': '0',
                'volume': '0',
                'amount': f"{float(amount):.1f}" if amount not in (None, "") else '0',
                'up': '',
                'down': '',
                '_source': 'db_fallback',
            })
        return result
    except Exception:
        log.exception('_fallback_sectors_from_db: LGDB 板块查询失败')
        return []


def get_sectors_from_db(date=None):
    """兜底：从 LGDB 每日板块读昨日/今日板块（同花顺被墙时用）。"""
    if date is None:
        dates = lgdb.fetch_recent_dates(
            lgdb.TABLE_SECTOR,
            "%Y-%m-%d",
            limit=1,
            lookback_days=45,
        )
        if not dates:
            return []
        date = dates[0]
    data = lgdb.vals(lgdb.TABLE_SECTOR, str(date))
    rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
    rows.sort(key=lambda r: float(r.get("change_pct") or 0), reverse=True)
    result = []
    for i, r in enumerate(rows):
        amount = r.get("amount")
        result.append({
            'rank': i + 1,
            'name': r.get("sector_name") or "",
            'pct': float(r.get("change_pct") or 0),
            'capital_in': '0',
            'volume': '0',
            'amount': f"{float(amount):.1f}" if amount not in (None, "") else '0',
            'up': '',
            'down': '',
        })
    return result


def get_holdings():
    """从 LGDB 资金流水恢复当前持仓（含按买入流水推导的成本）。"""
    return [{
        'code': row[0],
        'name': row[1],
        'qty': row[2],
        'avg_cost': row[3],
        'peak_price': row[3],
        'stop_loss': row[6],
        'original_cost': row[7],
    } for row in lgdb.fetch_holdings_for_report()]


def get_holdings_status():
    """持仓状态：现金/持仓比例/浮盈亏总额"""
    holdings = get_holdings()
    if not holdings:
        return {
            'empty': True, 'total_value': 0, 'total_cost': 0,
            'pnl': 0, 'pnl_pct': 0, 'items': [],
            'occupied_categories': set(), 'total_qty': 0,
        }
    total_cost = total_value = 0
    total_original_cost = 0
    items = []
    categories = set()
    for h in holdings:
        rt = get_realtime(h['code'])
        if not rt:
            continue
        cost = h['qty'] * h['avg_cost']
        original_cost_total = h['qty'] * h['original_cost']
        value = h['qty'] * rt['cur']
        pnl = value - cost
        pnl_pct = (rt['cur']/h['original_cost']-1)*100 if h['original_cost']>0 else 0
        total_cost += cost
        total_original_cost += original_cost_total
        total_value += value
        for sector, (etf_code, _, category) in SECTOR_TO_ETF.items():
            if etf_code == h['code']:
                categories.add(category)
                break
        items.append({
            **h, 'cur': rt['cur'], 'chg_pct': rt['chg_pct'],
            'value': value, 'cost': cost, 'pnl': pnl, 'pnl_pct': pnl_pct,
        })
    return {
        'empty': False, 'total_value': total_value, 'total_cost': total_cost,
        'pnl': total_value - total_cost,
        'pnl_pct': (total_value/total_original_cost-1)*100 if total_original_cost>0 else 0,
        'items': items, 'occupied_categories': categories,
        'total_qty': sum(h['qty'] for h in holdings),
    }


def match_etf_for_sector(sector_name):
    """板块名 → ETF信息"""
    if sector_name in SECTOR_TO_ETF:
        code, name, category = SECTOR_TO_ETF[sector_name]
        return {'code': code, 'name': name, 'category': category}
    for key, (code, name, category) in SECTOR_TO_ETF.items():
        if key in sector_name or sector_name in key:
            return {'code': code, 'name': name, 'category': category}
    return None


def check_success_domain(sector_name):
    """检查是否历史成功领域"""
    for key, (stock, pnl) in SUCCESS_DOMAINS.items():
        if key in sector_name or sector_name in key:
            return {'stock': stock, 'pnl': pnl}
    return None


def get_market_snapshot():
    """大盘快照 沪指/深指/创业板"""
    result = {}
    for code, name in [('000001','sh'),('399001','sz'),('399006','cy')]:
        rt = get_realtime(code)
        if rt:
            result[name] = rt
    return result


def compute_holdings_advice(new_sector_category, holdings_status):
    """基于持仓状态给新机会的建议"""
    if holdings_status['empty']:
        return {
            'level': 'green',
            'text': "✅ 当前空仓 → 可试探10-15%仓位",
            'suggested_pct': 12,
        }

    total_cost = holdings_status['total_cost']
    total_available = _lgdb_latest_cash_balance()
    used_pct = total_cost / (total_cost + total_available) * 100 if total_cost > 0 else 0

    losing = [i for i in holdings_status['items'] if i['pnl_pct'] < -5]
    if losing:
        return {
            'level': 'red',
            'text': f"⚠️ 现有持仓浮亏严重（{losing[0]['name']} {losing[0]['pnl_pct']:.1f}%）\n   → 先处理旧仓，暂不新建仓位",
            'suggested_pct': 0,
        }

    if new_sector_category in holdings_status['occupied_categories']:
        return {
            'level': 'yellow',
            'text': f"⚠️ 你已持有【{new_sector_category}】大类标的\n   → 不建议重复建仓，考虑加仓现有的",
            'suggested_pct': 0,
        }

    if used_pct > 25:
        return {
            'level': 'yellow',
            'text': f"⚠️ 当前仓位已{used_pct:.0f}%（上限30%）\n   → 若新建仓，只能5%以内试探",
            'suggested_pct': 5,
        }

    remaining = 30 - used_pct
    suggest = min(15, remaining)
    return {
        'level': 'green',
        'text': f"✅ 当前仓位{used_pct:.0f}%，可再增{suggest:.0f}%",
        'suggested_pct': suggest,
    }


def is_success_domain_text(sector):
    """返回成功领域标注文本"""
    sd = check_success_domain(sector)
    if sd:
        return f"🏆 你的{sd['stock']}在此赚过{sd['pnl']}元"
    return ""


if __name__ == "__main__":
    # 快速自测
    print("─── 大盘快照 ───")
    m = get_market_snapshot()
    for k, v in m.items():
        print(f"  {k}: {v['name']} {v['cur']:.2f} {v['chg_pct']:+.2f}%")

    print("\n─── 板块实时 TOP5 ───")
    sectors = get_sectors_realtime()
    for s in sectors[:5]:
        print(f"  {s['rank']}. {s['name']:<10} {s['pct']:+.2f}%")

    print("\n─── 持仓 ───")
    hs = get_holdings_status()
    if hs['empty']:
        print("  空仓")
    else:
        print(f"  总市值 {hs['total_value']:.0f}  浮盈亏 {hs['pnl']:+.0f} ({hs['pnl_pct']:+.2f}%)")
