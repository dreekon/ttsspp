#!/usr/bin/env python3
"""
每日复盘 v4 — 大盘全景 + 板块趋势排序 + 新闻支撑
2026-07-28 重写版

不修改旧版 daily_board_report.py / daily_review.py
完全独立，复用共享库（db, config, retry_utils）

数据依赖（按时间线）：
  15:10 板块/概念数据 → daily_sectors, daily_concepts
  15:35 情绪数据 → daily_sentiment
  18:00 日K线 → etf_klines (ETF先跑, 已到位)
  18:10 两融 → daily_margin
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

import json, math, os, re, time, urllib.request
from collections import defaultdict
from datetime import datetime
import logging

from db import get_conn, DB_PATH
from config import setup_logging
from retry_utils import requests_get as _retry_get
from review_schema import ensure_review_schema

log = logging.getLogger(__name__)

# ── 常量 ────────────────────────────────────────────────────

S8_CODES = [
    '159915','510300','588000','513100','513030','513520',
    '513310','501225','513290','518880','159985','160723',
    '512890','161716','511880',
]
S8_NAMES = {
    '159915':'创业板','510300':'沪深300','588000':'科创50','513100':'纳指国泰',
    '513030':'德国ETF','513520':'日经ETF','513310':'中韩半导体',
    '501225':'全球芯片','513290':'纳指生物','518880':'黄金ETF',
    '159985':'豆粕ETF','160723':'原油LOF','512890':'红利低波',
    '161716':'招商双债','511880':'银华日利',
}

MINIFLUX_URL = "http://10.10.10.10:8080/v1/entries"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"

# ── 工具函数 ────────────────────────────────────────────────

def safe_float(v):
    if v and str(v).strip():
        try: return float(v)
        except: return 0.0
    return 0.0

def get_current_price(code):
    """腾讯实时行情"""
    prefix = "sh" if code.startswith(('5','6')) else "sz"
    try:
        text = _retry_get(f"http://qt.gtimg.cn/q={prefix}{code}", timeout=10, retries=3)
        if text is None: return None, None
        parts = text.split("~")
        if len(parts) > 45:
            return float(parts[3]), float(parts[32])
    except: pass
    return None, None

# ── 1. 大盘全景 ──────────────────────────────────────────────

def build_market_overview(conn):
    """大盘情绪：涨跌家数、成交量、北向、两融"""
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    # 情绪数据（涨停/跌停/炸板）
    sent = conn.execute(
        "SELECT * FROM daily_sentiment ORDER BY date DESC LIMIT 1"
    ).fetchone()
    if sent:
        up, down, broken, strong = sent[1], sent[2], sent[3], sent[4]
        lines.append(f"📊 情绪: 涨停{up} 跌停{down} 炸板{broken} 强势股{strong}")
        # 从 activity_score JSON 解析涨跌比
        score = sent[6]
        if score and score.startswith('['):
            try:
                items = json.loads(score)
                up_v = None
                down_v = None
                for item in items:
                    if item.get('item') == '上涨': up_v = item.get('value')
                    if item.get('item') == '下跌': down_v = item.get('value')
                if up_v and down_v and down_v > 0:
                    ratio = up_v / down_v
                    lines.append(f"   涨跌比: {up_v:.0f}:{down_v:.0f} ({ratio:.2f})")
            except: pass

    # 北向资金（仅当有有效数据时显示）
    nb = conn.execute(
        "SELECT date, total_net FROM north_bound WHERE date GLOB '2026-*' AND total_net != 0 ORDER BY date DESC LIMIT 1"
    ).fetchone()
    if nb:
        lines.append(f"💰 北向资金: {nb[1]:+.1f}亿 ({nb[0]})")
    else:
        lines.append("💰 北向资金: 数据待采集")

    # 两融余额
    mg = conn.execute(
        "SELECT date, total_balance FROM daily_margin ORDER BY date DESC LIMIT 1"
    ).fetchone()
    if mg:
        lines.append(f"🏦 两融余额: {mg[1]/1e8:.0f}亿 ({mg[0]})")

    # 大盘成交量（仅当有数据时；远程 daily_market 无 total_volume 列，用 volume）
    mk = conn.execute(
        "SELECT date, volume FROM daily_market WHERE volume IS NOT NULL ORDER BY date DESC LIMIT 5"
    ).fetchall()
    if len(mk) >= 5:
        vol_today = safe_float(mk[0][1])
        vol_avg = sum(safe_float(r[1]) for r in mk) / 5
        vol_ratio = vol_today / vol_avg if vol_avg > 0 else 0
        icon = "🔥" if vol_ratio > 1.3 else ("📉" if vol_ratio < 0.8 else "📊")
        lines.append(f"{icon} 成交量: 今日{vol_today/1e8:.0f}亿 / 5日均{vol_avg/1e8:.0f}亿 ({vol_ratio:.2f}倍)")

    return lines

# ── 2. 板块趋势排序（加权斜率）───────────────────────────────

def calc_weighted_slope(closes, period=15):
    """指数衰减加权斜率，同S8算法——用于价格序列"""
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
    """板块趋势强度：加权平均涨跌幅（pcts已是百分比值）"""
    if len(pcts) < 3:
        return 0.0
    n = len(pcts)
    w = [math.exp(i/(n-1)) for i in range(n)]  # 最新权重最大
    return sum(w[i]*pcts[i] for i in range(n)) / sum(w)

def build_sector_trend(conn):
    """对所有板块做加权斜率排序，找趋势信号"""
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    # 取最近5个交易日
    dates = [r[0] for r in conn.execute(
        "SELECT DISTINCT date FROM daily_sectors ORDER BY date DESC LIMIT 5"
    ).fetchall()]
    if len(dates) < 3:
        return ["⚠️ 板块数据不足"]

    dates_asc = sorted(dates)

    # 收集板块数据（含成交额；远程 daily_sectors 无 vol_ratio 列，用 amount 算额比）
    sd = defaultdict(list)  # sector_name -> [(pct, amount), ...]
    for d in dates_asc:
        rows = conn.execute(
            "SELECT sector_name, change_pct, amount FROM daily_sectors WHERE date=? AND change_pct IS NOT NULL",
            (d,)
        ).fetchall()
        for row in rows:
            name, pct, amt = row[0], row[1], row[2] if len(row) > 2 else None
            sd[name].append({'pct': pct, 'vol': amt if amt else 0})

    # 计算每个板块的加权斜率
    results = []
    for name, items in sd.items():
        if len(items) < 3:
            continue
        pcts = [d['pct'] for d in items]
        vols = [d['vol'] for d in items]
        # 最新一天的额比（当日成交额/5日均成交额，替代已不存在的 vol_ratio 量比）
        avg_vol = sum(vols) / len(vols) if sum(vols) > 0 else 0
        latest_vol = vols[-1] / avg_vol if avg_vol > 0 else 0
        vol_icon = "🔥" if latest_vol > 1.2 else ("📊" if latest_vol >= 0.8 else "📉")
        slope = calc_sector_trend(pcts)
        # 拐点检测：前3日中至少2日为负，最后1日为正
        p3 = pcts[-3:] if len(pcts) >= 3 else pcts
        reversal = sum(1 for p in p3[:-1] if p < 0) >= 2 and p3[-1] > 0
        # 持续上升天数（从最近往前数连续>0的天数）
        streak = 0
        for p in reversed(pcts):
            if p > 0: streak += 1
            else: break
        sustained = streak >= 3

        results.append({
            'name': name,
            'slope': slope,
            'pct_3d': sum(p3),
            'pct_5d': sum(pcts),
            'avg_vol': latest_vol,
            'vol_icon': vol_icon,
            'reversal': reversal,
            'sustained': sustained,
            'streak': streak,
            'type': 'sector',
        })

    # 同法处理概念板块（含成交额；远程 daily_concepts 无 vol_ratio 列）
    cd = defaultdict(list)
    for d in dates_asc:
        rows = conn.execute(
            "SELECT concept_name, change_pct, amount FROM daily_concepts WHERE date=? AND change_pct IS NOT NULL",
            (d,)
        ).fetchall()
        for row in rows:
            name, pct, amt = row[0], row[1], row[2] if len(row) > 2 else None
            cd[name].append({'pct': pct, 'vol': amt if amt else 0})
    for name, items in cd.items():
        if len(items) < 3:
            continue
        pcts = [d['pct'] for d in items]
        vols = [d['vol'] for d in items]
        # 额比（当日成交额/5日均成交额）
        avg_vol = sum(vols) / len(vols) if sum(vols) > 0 else 0
        latest_vol = vols[-1] / avg_vol if avg_vol > 0 else 0
        vol_icon = "🔥" if latest_vol > 1.2 else ("📊" if latest_vol >= 0.8 else "📉")
        slope = calc_sector_trend(pcts)
        p3 = pcts[-3:] if len(pcts) >= 3 else pcts
        reversal = sum(1 for p in p3[:-1] if p < 0) >= 2 and p3[-1] > 0
        # 持续上升天数（从最近往前数连续>0的天数）
        streak = 0
        for p in reversed(pcts):
            if p > 0: streak += 1
            else: break
        sustained = streak >= 3
        results.append({
            'name': name,
            'slope': slope,
            'pct_3d': sum(p3),
            'pct_5d': sum(pcts),
            'avg_vol': latest_vol,
            'vol_icon': vol_icon,
            'reversal': reversal,
            'sustained': sustained,
            'streak': streak,
            'type': 'concept',
        })

    # 排序：斜率降序
    results.sort(key=lambda x: -x['slope'])

    # 过滤：只保留趋势强度>1.0
    active = [r for r in results if r['slope'] >= 1.0]
    # 拐点信号（放宽到>0.1即可）
    reversals = [r for r in results if r['reversal'] and r['slope'] >= 0.1]
    # 持续上升
    sustained = [r for r in results if r['sustained'] and r['slope'] >= 1.0]

    if active:
        lines.append(f"\n📈 趋势板块（强度≥1.0，共{len(active)}个）:")
        lines.append(f"   量比=当日量/5日均量  🔥>1.2放量  📊0.8~1.2平量  📉<0.8缩量")
        for r in active[:8]:
            tag = ""
            if r['reversal']: tag = " 🔄拐点"
            elif r['sustained']: tag = f" 🔥连{r['streak']}天"
            vol_display = f" {r['vol_icon']}{r['avg_vol']:.2f}" if r['avg_vol'] > 0 else ""
            lines.append(f"  {r['name']:<12} 强度{r['slope']:.2f}  3日{r['pct_3d']:+.1f}%  5日{r['pct_5d']:+.1f}%{vol_display}{tag}")
    else:
        lines.append("\n📈 趋势板块: 无（强度均<0.3）")

    if reversals:
        lines.append(f"\n🔄 拐点信号（前弱转强，共{len(reversals)}个）:")
        for r in reversals[:5]:
            lines.append(f"  {r['name']:<12} 强度{r['slope']:.2f}  3日{r['pct_3d']:+.1f}%")

    return lines

# ── 3. S8 动量（轻量，只取排名）─────────────────────────────

def build_s8_momentum(conn):
    """S8池动量排名"""
    lines = []
    s8_results = []
    for code in S8_CODES:
        rows = conn.execute(
            "SELECT close FROM daily_kline WHERE code=? ORDER BY date DESC LIMIT 20",
            (code,)
        ).fetchall()
        if len(rows) >= 15:
            closes = [r[0] for r in reversed(rows)]
            slope = calc_weighted_slope(closes)
            s8_results.append((code, S8_NAMES.get(code, code), slope, closes[-1]))

    s8_results.sort(key=lambda x: -x[2])
    buyable = [r for r in s8_results if r[2] >= 0.085]
    watch = [r for r in s8_results if 0 <= r[2] < 0.085]

    lines.append(f"\n🏆 S8动量排名:")
    if buyable:
        for code, name, slope, price in buyable[:3]:
            hold = " ← 持仓" if code == '160723' else ""
            lines.append(f"  {name:<10} 斜率{slope:.3f}  现价{price:.3f}{hold}")
    for code, name, slope, price in watch[:3]:
        lines.append(f"  {name:<10} 斜率{slope:.3f}  现价{price:.3f} (待观察)")

    return lines

# ── 4. 新闻支撑 ──────────────────────────────────────────────

def build_news_support(conn):
    """从Miniflux拉新闻，匹配热点板块"""
    lines = []
    try:
        req = urllib.request.Request(
            f"{MINIFLUX_URL}?status=unread&limit=20&order=published_at&direction=desc",
            headers={"X-Auth-Token": MINIFLUX_TOKEN},
        )
        resp = urllib.request.urlopen(req, timeout=15)
        data = json.loads(resp.read().decode())

        # 过滤：只保留财经/新闻类feed，过滤社交类
        feed_filter = ['财经','新闻','华尔街','宏观','期货','证券','股票','基金',
                       '市场','经济','金融','投资','行业','政策','国际']
        titles = []
        for e in data.get("entries", []):
            pub = e.get("published_at", "")[:10]
            feed_title = e.get("feed", {}).get("title", "")
            # 跳过社交类feed
            if any(kw in feed_title for kw in ['微博','小红书','抖音','视频','美女','娱乐']):
                continue
            # 标题包含财经关键词 或 来自财经feed
            title = e.get("title", "")
            is_finance = any(kw in feed_title for kw in feed_filter) or \
                         any(kw in title for kw in ['黄金','原油','A股','美股','期货','基金',
                                                     '市场','经济','政策','央行','板块'])
            if is_finance:
                titles.append({'title': title, 'feed': feed_title})

        if not titles:
            lines.append("\n📰 今日无未读新闻")
            return lines

        # 关键词 → 板块映射
        kw_map = {
            '原油':'原油','石油':'原油','能源':'原油',
            '黄金':'黄金','贵金属':'黄金',
            '半导体':'半导体','芯片':'半导体','集成电路':'半导体',
            'AI':'AI','人工智能':'AI','大模型':'AI','算力':'AI',
            '新能源':'新能源','光伏':'新能源','锂电':'新能源',
            '医药':'创新药','创新药':'创新药','生物':'创新药',
            '机器人':'机器人','人形机器人':'机器人',
            '军工':'军工','航天':'军工','国防':'军工',
            '煤炭':'煤炭','煤':'煤炭',
            '消费':'消费','白酒':'消费',
            '证券':'证券','券商':'证券','银行':'金融',
            '地产':'地产','房地产':'地产',
            '游戏':'游戏','传媒':'传媒',
            '红利':'红利低波','高股息':'红利低波',
            '跨境':'跨境','QDII':'跨境',
            '养殖':'养殖','猪':'养殖',
        }

        matched = []
        for t in titles:
            title = t['title']
            for kw, sector in kw_map.items():
                if kw in title:
                    matched.append((sector, title, t['feed']))
                    break

        if matched:
            lines.append(f"\n📰 新闻 → 板块关联:")
            seen_sectors = set()
            for sector, title, feed in matched[:8]:
                if sector not in seen_sectors:
                    lines.append(f"  {sector}: {title[:50]}")
                    seen_sectors.add(sector)
                else:
                    lines.append(f"    → {title[:40]}")
        else:
            lines.append("\n📰 今日新闻未匹配到热点板块")

    except Exception as e:
        log.warning(f"新闻采集异常: {e}")
        lines.append(f"\n📰 新闻: 采集失败 ({e})")

    return lines

# ── 5. 持仓状态 ──────────────────────────────────────────────

def build_holdings(conn):
    lines = []
    holdings = conn.execute("""
        SELECT code, name, position_balance, price, date
        FROM v_user_holdings
        WHERE position_balance > 0
    """).fetchall()

    if holdings:
        lines.append(f"\n💼 持仓:")
        # 远程 v_user_holdings 无 avg_cost/current_price/unrealized_pct：
        # 成本从 v_user_trades 加权买入价推导（截至该 code 持仓日），盈亏用实时价
        for code, name, qty, price, vdate in holdings:
            c = conn.execute(
                "SELECT SUM(price*qty)/SUM(qty) FROM v_user_trades "
                "WHERE code=? AND action LIKE '%买入%' AND date<=?",
                (code, vdate),
            ).fetchone()[0]
            cost = float(c) if c else price
            cur, _ = get_current_price(code)
            cur = cur or price
            pnl = (cur / cost - 1) * 100 if cost > 0 else 0
            urg = " 🔴止损线" if pnl < -5 else (" 🟡警惕" if pnl < -3 else "")
            lines.append(f"  {name}({code}) {qty}股 @{cost:.3f}→{cur:.3f} {pnl:+.2f}%{urg}")
    else:
        lines.append(f"\n💼 持仓: 空仓")

    return lines

# ── 主流程 ───────────────────────────────────────────────────

def generate_report():
    if not os.path.exists(DB_PATH):
        return "❌ 数据库不存在"

    lines = []
    today = datetime.now().strftime("%Y-%m-%d")
    lines.append(f"📊 每日复盘 v4 · {today}")
    lines.append("━" * 40)

    with get_conn() as conn:
        # 幂等重建依赖表（本地库被空文件覆盖后恢复结构，防止 Catalog Error）
        ensure_review_schema(conn)

        # 1. 大盘全景
        lines.extend(build_market_overview(conn))

        # 2. 板块趋势排序
        lines.extend(build_sector_trend(conn))

        # 3. S8动量
        lines.extend(build_s8_momentum(conn))

        # 4. 新闻支撑
        lines.extend(build_news_support(conn))

        # 5. 持仓
        lines.extend(build_holdings(conn))

    lines.append("\n" + "━" * 40)
    lines.append(f"⏰ {datetime.now().strftime('%H:%M')} · 每日复盘v4")
    return "\n".join(lines)

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=os.path.expanduser(TSP_HOME + "/scripts/trading/logs"), log_name="daily-board-review-v4.log")
    print(generate_report())
