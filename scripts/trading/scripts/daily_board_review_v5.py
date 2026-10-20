#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日复盘 v5 — 14:50 实时版
混合：实时API（当日行情/板块）+ DB历史（板块趋势/成交量对比）
可独立运行，不修改旧版。

输出: 飞书消息 + ${TSP_HOME}/scripts/trading/news/board/YYYY-MM-DD.md (存档)
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()
import json, math, os, re, sys, time, urllib.request
from collections import defaultdict, Counter
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Optional

import lgdb_reader as lgdb

# ── 配置 ──
MINIFLUX_URL = "http://10.10.10.10:8080/v1"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"
BOARD_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/news/board")
NEWS_RAW_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/news/raw")
os.makedirs(BOARD_DIR, exist_ok=True)

S8_CODES = [
    '159915','510300','588000','513100','513030','513520',
    '513310','501225','513290','518880','159985','160723',
    '512890','161716','511880',
]
S8_NAMES = {
    '159915':'创业板','510300':'沪深300','588000':'科创50','513100':'纳指',
    '513030':'德国ETF','513520':'日经ETF','513310':'中韩半导体',
    '501225':'全球芯片','513290':'纳指生物','518880':'黄金ETF',
    '159985':'豆粕ETF','160723':'原油LOF','512890':'红利低波',
    '161716':'招商双债','511880':'银华日利',
}

# ── HTTP 工具 ──

def http_get(url: str, timeout: int = 10, retries: int = 3) -> Optional[str]:
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            resp = urllib.request.urlopen(req, timeout=timeout)
            return resp.read().decode('utf-8', errors='replace')
        except Exception as e:
            if i < retries - 1:
                time.sleep(1)
            else:
                return None

def http_get_bytes(url: str, timeout: int = 10) -> Optional[bytes]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.read()
    except:
        return None

def em_api(secid: str, fields: str) -> Optional[dict]:
    url = f"https://push2.eastmoney.com/api/qt/stock/get?secid={secid}&fields={fields}"
    r = http_get(url)
    if r:
        try: return json.loads(r)
        except: return None
    return None

def em_clist(params: str) -> Optional[list]:
    """东方财富板块/个股列表，返回items列表"""
    url = f"https://push2.eastmoney.com/api/qt/clist/get?{params}"
    r = http_get(url)
    if not r:
        return None
    try:
        data = json.loads(r)
        diff = data.get('data', {}).get('diff', {})
        if isinstance(diff, dict):
            items = [diff[k] for k in sorted(diff.keys(), key=lambda x: int(x))]
        else:
            items = diff
        return items
    except:
        return None

# ── 工具函数 ──

def safe_float(v, default=0.0):
    if v is None: return default
    try: return float(v)
    except: return default

def calc_weighted_slope(closes, period=15):
    """指数衰减加权斜率"""
    if len(closes) < period:
        return 0.0
    c = list(closes[-period:])
    x = list(range(period))
    w = [math.exp(i/(period-1)) for i in range(period)]
    ws = sum(w)
    wx = sum(w[i]*x[i] for i in range(period))
    wy = sum(w[i]*c[i] for i in range(period))
    wxx = sum(w[i]*x[i]*x[i] for i in range(period))
    wxy = sum(w[i]*x[i]*c[i] for i in range(period))
    denom = ws*wxx - wx*wx
    if denom == 0:
        return 0.0
    slope = (ws*wxy - wx*wy) / denom
    y_mean = wy / ws
    return slope / y_mean * 100 if y_mean != 0 else 0.0

def calc_sector_trend(pcts):
    """板块趋势强度：加权平均涨跌幅"""
    if len(pcts) < 3:
        return 0.0
    n = len(pcts)
    w = [math.exp(i/(n-1)) for i in range(n)]
    return sum(w[i]*pcts[i] for i in range(n)) / sum(w)


# ═══════════════════════════════════════════════
# 1. 大盘全景
# ═══════════════════════════════════════════════

def get_market_overview() -> list:
    """实时大盘概况：指数、涨跌家数、成交额对比"""
    lines = []
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    lines.append(f"📊 每日复盘 v5 · {today}  {now.strftime('%H:%M')}")
    lines.append("━" * 40)

    # 三大指数
    indices = {
        '1.000001': '上证指数',
        '0.399001': '深证成指',
        '0.399006': '创业板指',
    }
    index_prices = []
    for secid, name in indices.items():
        d = em_api(secid, 'f43,f44,f45,f46,f47,f48,f170,f171')
        if d and d.get('data'):
            data = d['data']
            price = data.get('f43', 0) / 100
            pct = data.get('f170', 0) / 100
            preclose = data.get('f46', 0) / 100
            change = price - preclose
            index_prices.append((name, price, change, pct))
    if index_prices:
        line = "  ".join(f"{n} {p:.2f} ({c:+.2f},{pct:+.2f}%)" for n, p, c, pct in index_prices)
        lines.append(f"📈 {line}")

    # 涨跌家数（LGDB 每日情绪，本地取最新）
    try:
        sent = lgdb.fetch_sentiment_latest()
        if sent:
            lines.append(
                f"📊 情绪: 涨停{sent.get('limit_up_count')} "
                f"跌停{sent.get('limit_down_count')} "
                f"炸板{sent.get('broken_up_count')} "
                f"强势股{sent.get('strong_count')}"
            )

        # 实时总股票数
        items = em_clist("pn=1&pz=1&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12")
        if items is not None:
            # 从API获取total
            url = f"https://push2.eastmoney.com/api/qt/clist/get?pn=1&pz=1&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12"
            r = http_get(url)
            if r:
                d = json.loads(r)
                total = d.get('data', {}).get('total', 0)
                lines.append(f"📊 A股共{total}只")
    except:
        pass

    # 成交额（实时）+ 5日均量对比
    try:
        # 今日成交额
        d = em_api('1.000001', 'f43,f48')
        vol_today = d.get('data', {}).get('f48', 0) / 1e8 if d else 0
        lines.append(f"💰 成交额: {vol_today:.0f}亿")

        # 5日均量（从 LGDB 每日大盘 本地取，等价原 volume ORDER BY date DESC LIMIT 5）
        try:
            rows = [
                (r.get('date'), r.get('volume'))
                for r in lgdb.vals(lgdb.TABLE_MARKET)
                if r.get('volume') is not None
            ]
            rows.sort(key=lambda r: str(r[0] or ''), reverse=True)
            rows = rows[:5]
            if len(rows) >= 5:
                vols = [safe_float(r[1]) for r in rows]
                vol_avg = sum(vols) / 5
                vol_ratio = vol_today / vol_avg if vol_avg > 0 else 0
                icon = "🔥" if vol_ratio > 1.3 else ("📉" if vol_ratio < 0.8 else "📊")
                lines.append(f"{icon} 量比: {vol_today:.0f}亿 / 5日均{vol_avg:.0f}亿 ({vol_ratio:.2f}倍)")
        except:
            pass
    except:
        pass

    return lines


# ═══════════════════════════════════════════════
# 2. 板块排行 + 趋势斜率
# ═══════════════════════════════════════════════

def get_sector_analysis() -> list:
    """板块排行TOP10 + 趋势斜率 + 连续天数 + 拐点"""
    lines = []

    # 今日板块排行（实时）
    items = em_clist("pn=1&pz=15&po=1&fid=f3&fs=m:90+t:2&fields=f12,f14,f3,f62")
    if not items:
        return ["⚠️ 板块数据获取失败"]

    # 建立板块名称→资金流入映射（供趋势板块使用，模糊匹配）
    fund_map = {}
    for item in items:
        name = item.get('f14', '')
        fund = item.get('f62', 0) / 1e8 if item.get('f62') else 0
        if name:
            fund_map[name] = fund
    # 也传原始items，供趋势函数做模糊匹配
    api_items = items

    # 今日TOP10（精简版，不带资金流入）
    lines.append(f"\n📈 板块排行TOP10:")
    for i, item in enumerate(items[:10], 1):
        name = item.get('f14', '')
        pct = item.get('f3', 0) / 100
        icon = "🏆" if i == 1 else ""
        lines.append(f"  {icon}{i}. {name:<12} {pct:+.2f}%")

    # 多日板块趋势（LGDB 每日板块；最近 5 个自然日切片）
    try:
        dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, limit=5)
    except Exception:
        dates = []

    if len(dates) >= 3:
        lines.append(f"\n📈 趋势板块（强度≥1.0）:")
        if len(dates) >= 3:
            # 多日板块趋势分析（同v4算法）
            lines.extend(_build_sector_trend_from_db(dates[:5], fund_map, api_items))
    else:
        lines.append(f"\n📈 趋势板块: 历史数据不足（仅{len(dates)}天）")

    return lines


def _build_sector_trend_from_db(dates: list, fund_map: dict = None, api_items: list = None) -> list:
    """从DB取多日板块数据，计算趋势斜率（同v4算法）
    fund_map: 板块名称→资金流入（亿），来自实时API
    api_items: 原始API items列表，用于模糊匹配名称"""
    lines = []
    if fund_map is None:
        fund_map = {}
    if api_items is None:
        api_items = []

    # 缓存：DB板块名→API板块名的模糊匹配
    _name_cache = {}
    def fuzzy_fund(db_name):
        """模糊匹配DB板块名到API板块名，返回资金流入"""
        if db_name in _name_cache:
            return _name_cache[db_name]
        # 精确匹配
        if db_name in fund_map:
            _name_cache[db_name] = fund_map[db_name]
            return fund_map[db_name]
        # 模糊匹配：找相似度最高的API板块名
        best_score = 0
        best_name = None
        for api_name in fund_map:
            # 用最长公共子序列相似度
            score = SequenceMatcher(None, db_name, api_name).ratio()
            if score > best_score:
                best_score = score
                best_name = api_name
        # 相似度>0.5才算匹配上
        if best_score > 0.5:
            _name_cache[db_name] = fund_map[best_name]
            return fund_map[best_name]
        _name_cache[db_name] = 0
        return 0
    dates_asc = sorted(dates)
    sd = defaultdict(list)
    try:
        for d in dates_asc:
            rows = lgdb.vals(lgdb.TABLE_SECTOR, str(d))
            for row in rows:
                name = row.get('sector_name')
                pct = row.get('change_pct')
                amt = row.get('amount')
                if pct is None:
                    continue
                sd[name].append({'pct': pct, 'vol': amt if amt else 0})
    except Exception as e:
        return [f"⚠️ 数据库查询失败: {e}"]

    results = []
    for name, items in sd.items():
        if len(items) < 3:
            continue
        pcts = [d['pct'] for d in items]
        vols = [d['vol'] for d in items]
        # 额比（当日成交额/5日均成交额，替代 vol_ratio 量比）
        avg_vol = sum(vols) / len(vols) if sum(vols) > 0 else 0
        latest_vol = vols[-1] / avg_vol if avg_vol > 0 else 0
        vol_icon = "🔥" if latest_vol > 1.2 else ("📊" if latest_vol >= 0.8 else "📉")
        slope = calc_sector_trend(pcts)
        p3 = pcts[-3:] if len(pcts) >= 3 else pcts
        reversal = sum(1 for p in p3[:-1] if p < 0) >= 2 and p3[-1] > 0
        streak = 0
        for p in reversed(pcts):
            if p > 0: streak += 1
            else: break
        sustained = streak >= 3
        results.append({
            'name': name, 'slope': slope,
            'pct_3d': sum(p3), 'pct_5d': sum(pcts),
            'vol_icon': vol_icon, 'avg_vol': latest_vol,
            'reversal': reversal, 'sustained': sustained, 'streak': streak,
        })

    results.sort(key=lambda x: -x['slope'])
    active = [r for r in results if r['slope'] >= 1.0]
    reversals = [r for r in results if r['reversal'] and r['slope'] >= 0.1]
    sustained = [r for r in results if r['sustained'] and r['slope'] >= 1.0]

    lines.append(f"   量比=当日/5日均量  🔥>1.2放量  📊0.8~1.2平量  📉<0.8缩量")
    lines.append(f"   {'板块':<12} {'强度':<6} {'3日':<7} {'量比':<6} {'资金流入':<8} {'信号':<10}")
    if active:
        for r in active[:8]:
            tag = ""
            if r['reversal']: tag = " 🔄拐点"
            elif r['sustained']: tag = f" 🔥连{r['streak']}天"
            vol_display = f" {r['vol_icon']}" if r['avg_vol'] > 0 else ""
            fund = fuzzy_fund(r['name'])
            fund_str = f"{fund:+.1f}亿" if fund != 0 else "-"
            lines.append(f"  {r['name']:<12} {r['slope']:<6.2f} {r['pct_3d']:<+7.1f}%{vol_display} {fund_str:<8} {tag}")
    else:
        lines.append(f"  （无，强度均<1.0）")

    # 量比+资金流入综合分析
    if active:
        vol_fund_ok = 0
        vol_fund_ko = 0
        for r in active[:5]:
            fund = fuzzy_fund(r['name'])
            if r['avg_vol'] > 1.2 and fund > 0:
                vol_fund_ok += 1
            elif r['avg_vol'] > 1.2 and fund < 0:
                vol_fund_ko += 1
        parts = []
        if vol_fund_ok > 0:
            parts.append(f"放量+资金流入 {vol_fund_ok}个 ✅")
        if vol_fund_ko > 0:
            parts.append(f"放量+资金流出 {vol_fund_ko}个 ⚠️")
        if parts:
            lines.append(f"  量价分析: {' | '.join(parts)}")
        else:
            lines.append(f"  量价分析: 无明显放量信号")

    if reversals:
        lines.append(f"\n🔄 拐点信号（前弱转强）:")
        for r in reversals[:5]:
            lines.append(f"  {r['name']:<12} 强度{r['slope']:.2f}  3日{r['pct_3d']:+.1f}%")

    return lines


# ═══════════════════════════════════════════════
# 3. S8动量（实时）
# ═══════════════════════════════════════════════

def get_s8_momentum() -> list:
    """S8池实时动量"""
    lines = []
    results = []

    for code in S8_CODES:
        prefix = "sh" if code.startswith(('5','6')) else "sz"
        url = f"http://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={prefix}{code},day,,,20,qfq"
        r = http_get(url, timeout=5)
        if not r:
            continue
        try:
            data = json.loads(r)
            data_key = (prefix + code).lower()
            days = None
            for key in ['qfqday', 'day', 'hfqday']:
                days = data.get('data', {}).get(data_key, {}).get(key, [])
                if days:
                    break
            if not days or len(days) < 15:
                continue
            closes = [float(d[2]) for d in days[-20:]]
            price = closes[-1]
            slope = calc_weighted_slope(closes)
            results.append((code, S8_NAMES.get(code, code), slope, price))
        except:
            continue

    if not results:
        return ["⚠️ S8动量数据获取失败"]

    results.sort(key=lambda x: -x[2])
    buyable = [r for r in results if r[2] >= 0.085]
    watch = [r for r in results if 0 <= r[2] < 0.085]

    lines.append(f"\n🏆 S8动量排名:")
    if buyable:
        for code, name, slope, price in buyable[:3]:
            hold = " ← 持仓" if code == '160723' else ""
            lines.append(f"  {name:<10} 斜率{slope:.3f}  现价{price:.3f}{hold}")
    for code, name, slope, price in watch[:3]:
        lines.append(f"  {name:<10} 斜率{slope:.3f}  现价{price:.3f} (待观察)")

    return lines


# ═══════════════════════════════════════════════
# 4. 新闻支撑（用collect_news.py产出）
# ═══════════════════════════════════════════════

def get_news_support() -> list:
    """从collect_news.py输出的JSON读取新闻，匹配板块"""
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    # 优先读collect_news.py的产出
    news_path = os.path.join(NEWS_RAW_DIR, f"{today}.json")
    if os.path.exists(news_path):
        try:
            with open(news_path) as f:
                data = json.load(f)
            cn_finance = data.get('cn_finance', [])
            if cn_finance:
                # 关键词匹配（同v4的映射）
                kw_map = {
                    '原油':'原油','石油':'原油','能源':'原油',
                    '黄金':'黄金','贵金属':'黄金',
                    '半导体':'半导体','芯片':'半导体','集成电路':'半导体','存储':'存储',
                    'AI':'AI','人工智能':'AI','大模型':'AI','算力':'AI',
                    '新能源':'新能源','锂电':'新能源','光伏':'新能源','电池':'电池',
                    '医药':'医药','创新药':'医药','医疗':'医药',
                    '机器人':'机器人','人形机器人':'机器人',
                    '军工':'军工','航天':'军工','国防':'军工',
                    '消费':'消费','白酒':'消费','零售':'消费',
                    '地产':'地产','房地产':'地产',
                    '证券':'证券','券商':'证券','银行':'金融',
                    '红利':'红利','高股息':'红利',
                    'MLCC':'MLCC','光模块':'光模块','CPO':'CPO',
                    '煤炭':'煤炭','煤':'煤炭',
                    '养殖':'养殖','猪':'养殖',
                }

                matched = defaultdict(list)
                for item in cn_finance:
                    title = item.get('title', '')
                    for kw, sector in kw_map.items():
                        if kw in title:
                            matched[sector].append(title)
                            break

                if matched:
                    lines.append(f"\n📰 热点新闻:")
                    for sector, titles in list(matched.items())[:8]:
                        lines.append(f"  {sector}: {titles[0][:50]}")
                        for t in titles[1:2]:
                            lines.append(f"    → {t[:45]}")
                else:
                    lines.append(f"\n📰 今日未匹配到热点新闻")
                return lines
        except:
            pass

    # 备用：从Miniflux直接拉
    try:
        after = int(datetime.now().timestamp() - 86400 * 2)
        req = urllib.request.Request(
            f"{MINIFLUX_URL}/entries?after={after}&limit=30&order=published_at&direction=desc",
            headers={"X-Auth-Token": MINIFLUX_TOKEN},
        )
        resp = urllib.request.urlopen(req, timeout=15)
        data = json.loads(resp.read().decode())

        kw_map = {
            '原油':'原油','石油':'原油',
            '黄金':'黄金',
            '半导体':'半导体','芯片':'半导体',
            'AI':'AI','人工智能':'AI',
            '新能源':'新能源','锂电':'新能源','电池':'电池',
            '医药':'医药','医疗':'医药',
            '机器人':'机器人',
            '消费':'消费','白酒':'消费',
            '地产':'地产',
        }

        matched = defaultdict(list)
        for e in data.get('entries', []):
            title = e.get('title', '')
            feed = e.get('feed', {}).get('title', '')
            if any(kw in feed for kw in ['微博','视频']):
                continue
            for kw, sector in kw_map.items():
                if kw in title:
                    matched[sector].append(title)
                    break

        if matched:
            lines.append(f"\n📰 热点新闻:")
            for sector, titles in list(matched.items())[:8]:
                lines.append(f"  {sector}: {titles[0][:50]}")
        else:
            lines.append(f"\n📰 今日无热点新闻")
    except:
        lines.append(f"\n📰 新闻: 获取失败")

    return lines


# ═══════════════════════════════════════════════
# 5. 持仓（实时行情）
# ═══════════════════════════════════════════════

def get_holdings_live() -> list:
    """实时持仓盈亏"""
    lines = []
    try:
        code = '160723'
        prefix = "sz"
        raw = http_get_bytes(f"http://qt.gtimg.cn/q={prefix}{code}", timeout=5)
        if raw:
            text = raw.decode('gbk', errors='replace')
            parts = text.split("~")
            if len(parts) > 45:
                price = float(parts[3]) if parts[3] else 0
                name = parts[1]
                pct = float(parts[32]) if parts[32] else 0
                high = float(parts[33]) if parts[33] else 0
                low = float(parts[34]) if parts[34] else 0
                open_p = float(parts[5]) if parts[5] else 0
                preclose = float(parts[4]) if parts[4] else 0

                cost = 2.088
                qty = 10400
                pnl_pct = (price - cost) / cost * 100
                pnl_amt = (price - cost) * qty

                lines.append(f"\n💼 持仓: {name}({code})")
                lines.append(f"  现价 {price:.3f}  成本 {cost:.3f}  {pnl_pct:+.2f}% ({pnl_amt:+.0f}元)")
                lines.append(f"  开盘 {open_p:.3f}  最高 {high:.3f}  最低 {low:.3f}  {pct:+.2f}%")
                # 止损
                atr = 0.156
                stop = cost - 2 * atr
                gap = (price - stop) / price * 100
                lines.append(f"  止损 {stop:.3f}  (距现价 {gap:.1f}%)")
                # 溢价（净值；LGDB 基金净值）
                try:
                    nav = lgdb.fetch_latest_nav(code)
                    if nav and nav[1]:
                        premium = (price - nav[1]) / nav[1] * 100
                        lines.append(f"  净值 {nav[1]:.4f} ({nav[0]})  溢价率 {premium:+.2f}%")
                except:
                    pass
        else:
            lines.append(f"\n💼 持仓: 行情获取失败")
    except Exception as e:
        lines.append(f"\n💼 持仓: 异常 {e}")

    return lines


# ═══════════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════════

def generate_report() -> str:
    lines = []
    lines.extend(get_market_overview())
    lines.extend(get_sector_analysis())
    lines.extend(get_news_support())
    lines.extend(get_holdings_live())
    lines.append("\n" + "━" * 40)
    lines.append(f"⏰ {datetime.now().strftime('%H:%M')} · 每日复盘v5 (实时+DB混合)")
    lines.append("📌 数据来源: 东方财富/腾讯行情/Miniflux/DB历史")
    return "\n".join(lines)


def main():
    print(f"{'='*60}")
    print(f"每日复盘 v5 · {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"{'='*60}")

    report = generate_report()
    print(report)

    today = datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(BOARD_DIR, f"{today}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"\n✅ 已存档: {path}")

    return report


if __name__ == "__main__":
    main()
