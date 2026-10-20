#!/usr/bin/env python3
"""
每日复盘 v6 — 大盘全景 + 板块趋势排序 + 新闻全量
2026-08-13 升级版（基于 v4）

修复 v4 的问题：
1. 成交量"0亿" → 用 daily_market 三指数 amount 求和
2. 北向资金占位 → 远程无 north_bound 数据时删除该行
3. S8 池 → S10 实盘池 + 溢价标记
4. 新闻只 20 条 → 近24h 全量分页拉取（created_at 过滤）
5. 新增：大盘三指数行、当日领涨/领跌 TOP5

数据依赖（按时间线）：
  15:10 板块/概念数据 → daily_sectors, daily_concepts
  15:35 情绪数据 → daily_sentiment
  18:00 日K线 → daily_kline (ETF先跑, 已到位)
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
from datetime import datetime, timedelta
import logging

import lgdb_reader as lgdb
from config import setup_logging
from retry_utils import requests_get as _retry_get

log = logging.getLogger(__name__)

# ── 常量 ────────────────────────────────────────────────────

S10_CODES = [
    '159915','588000','513100','513310','501225',
    '513290','518880','159985','160723','511880',
]
S10_NAMES = {
    '159915':'创业板','588000':'科创50','513100':'纳指国泰','513310':'中韩半导体',
    '501225':'全球芯片','513290':'纳指生物','518880':'黄金ETF','159985':'豆粕ETF',
    '160723':'原油LOF','511880':'银华日利',
}
# 溢价敏感品种（>10% 提示）
PREMIUM_SENSITIVE = {'160723', '513100'}

MINIFLUX_URL = "http://10.10.10.10:8080/v1/entries"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"

INDEX_CODES = {'sh000001': '上证指数', 'sz399001': '深证成指', 'sz399006': '创业板指'}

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

def build_market_overview(conn=None):
    """大盘情绪：指数、涨跌家数、成交量、两融"""
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    # 0. 大盘三指数（新增）
    idx = [
        (r.get('index_code'), r.get('close'), r.get('change_pct'))
        for r in lgdb.fetch_market_latest_index_rows()
        if r.get('index_code') in ('sh000001', 'sz399001', 'sz399006')
    ]
    if idx:
        idx_lines = []
        for code, close, chg in idx:
            name = INDEX_CODES.get(code, code)
            idx_lines.append(f"{name} {safe_float(close):.2f} {safe_float(chg):+.2f}%")
        # 单空格+·分隔：双空格会被飞书当列边界渲染错乱（2026-09-01 格式修复）
        lines.append("📊 大盘: " + " · ".join(idx_lines))
        lines.append("")

    # 情绪数据（涨停/跌停/炸板）— 带数据日期标注（2026-09-01 用户要求：14:50 报告常读到上一交易日，必须可见）
    sent = lgdb.fetch_sentiment_latest()
    if sent:
        sent_date = str(sent.get('date') or '')
        # date 存储为 YYYYMMDD → 转 YYYY-MM-DD
        if len(sent_date) == 8 and sent_date.isdigit():
            sent_date = f"{sent_date[:4]}-{sent_date[4:6]}-{sent_date[6:]}"
        lines.append(
            f"📊 情绪({sent_date}): 涨停{sent.get('limit_up_count')} "
            f"跌停{sent.get('limit_down_count')} "
            f"炸板{sent.get('broken_up_count')} "
            f"强势股{sent.get('strong_count')}"
        )
        # 从 activity_score JSON 解析涨跌比
        score = sent.get('activity_score')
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
                    # 去缩进+跟情绪行同日期（3空格缩进会被飞书渲染成代码块样式）
                    lines.append(f"涨跌比({sent_date}): {up_v:.0f}:{down_v:.0f} ({ratio:.2f})")
            except: pass

    # 两融余额
    mg = lgdb.fetch_margin_latest()
    if mg:
        total = safe_float(mg.get('total_balance'))
        lines.append(f"🏦 两融余额: {total/1e8:.0f}亿 ({mg.get('date')})")

    # 大盘成交量：三指数 amount 求和（修复 v4 用单指数 volume 的 bug）
    # amount 单位=元 → /1e8 转亿
    mk_by_date = defaultdict(float)
    for row in lgdb.vals(lgdb.TABLE_MARKET):
        if row.get('index_code') in ('sh000001', 'sz399001', 'sz399006') and row.get('amount') is not None:
            mk_by_date[str(row.get('date') or '')] += safe_float(row.get('amount'))
    mk = [(d, v) for d, v in sorted(mk_by_date.items(), key=lambda x: x[0], reverse=True)[:5]]
    if len(mk) >= 2:
        vol_today = safe_float(mk[0][1]) / 1e8
        vol_avg = sum(safe_float(r[1]) for r in mk) / len(mk) / 1e8
        if vol_today > 0:
            vol_ratio = vol_today / vol_avg if vol_avg > 0 else 0
            icon = "🔥" if vol_ratio > 1.3 else ("📉" if vol_ratio < 0.8 else "📊")
            mk_date = mk[0][0]
            if len(mk_date) == 8 and mk_date.isdigit():
                mk_date = f"{mk_date[:4]}-{mk_date[4:6]}-{mk_date[6:]}"
            lines.append(f"{icon} 两市成交({mk_date}): 今日{vol_today:.0f}亿 / 5日均{vol_avg:.0f}亿 ({vol_ratio:.2f}倍)")
        else:
            # 最新一天成交额缺失（采集链路未到位），用最近有效日并标注
            valid = [(r[0], safe_float(r[1]) / 1e8) for r in mk if safe_float(r[1]) > 0]
            if valid:
                lines.append(f"⚠️ 两市成交: 今日数据未采集（最新有效 {valid[0][0]} {valid[0][1]:.0f}亿 / 5日均{vol_avg:.0f}亿）")
            else:
                lines.append("⚠️ 两市成交: 数据缺失")
    elif len(mk) == 1:
        vol_today = safe_float(mk[0][1]) / 1e8
        lines.append(f"📊 两市成交: 今日{vol_today:.0f}亿 (仅1日数据)")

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

def build_sector_trend(conn=None):
    """对所有板块做加权斜率排序，找趋势信号 + 当日领涨/领跌"""
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")

    # 取最近5个交易日
    dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, limit=5)
    if len(dates) < 3:
        return ["⚠️ 板块数据不足"]

    dates_asc = sorted(dates)
    latest_date = dates_asc[-1]

    # 当日领涨/领跌 TOP5（新增）
    latest_rows = [
        (r.get('sector_name'), r.get('change_pct'))
        for r in lgdb.vals(lgdb.TABLE_SECTOR, latest_date)
        if r.get('change_pct') is not None
    ]
    if latest_rows:
        sorted_rows = sorted(latest_rows, key=lambda r: -safe_float(r[1]))
        top = [(r[0], safe_float(r[1])) for r in sorted_rows[:5] if safe_float(r[1]) > 0]
        bot = [(r[0], safe_float(r[1])) for r in sorted_rows[-5:] if safe_float(r[1]) < 0]
        if top:
            # 单空格连接：双空格会被合并器误判为对齐表格行（2026-08-31 格式修复）
            lines.append(f"\n🔴 领涨 ({latest_date}): " + " ".join(f"{n}+{p:.1f}%" for n, p in top))
        if bot:
            lines.append(f"🟢 领跌 ({latest_date}): " + " ".join(f"{n}{p:.1f}%" for n, p in bot))
        lines.append(f"板块总数: {len(latest_rows)}")

    # 收集板块数据（含成交额；远程 daily_sectors 无 vol_ratio 列，用 amount 算额比）
    sd = defaultdict(list)  # sector_name -> [(pct, amount), ...]
    for d in dates_asc:
        rows = lgdb.vals(lgdb.TABLE_SECTOR, d)
        for row in rows:
            name = row.get('sector_name')
            pct = row.get('change_pct')
            amt = row.get('amount')
            if pct is None:
                continue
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

    # 同法处理概念板块
    cd = defaultdict(list)
    for d in dates_asc:
        rows = lgdb.vals(lgdb.TABLE_CONCEPT, d)
        for row in rows:
            name = row.get('concept_name')
            pct = row.get('change_pct')
            amt = row.get('amount')
            if pct is None:
                continue
            cd[name].append({'pct': pct, 'vol': amt if amt else 0})
    for name, items in cd.items():
        if len(items) < 3:
            continue
        pcts = [d['pct'] for d in items]
        vols = [d['vol'] for d in items]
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
        lines.append("\n📈 趋势板块（强度≥1.0，共{0}个）:".format(len(active)))
        lines.append("量比=当日量/5日均量 · 🔥>1.2放量 · 📊0.8~1.2平量 · 📉<0.8缩量")
        # 直接输出 markdown 表格（列名含"强度"，合并器识别为表头，避免误拆错位）
        lines.append("| 板块 | 强度 | 3日 | 5日 | 量比 | 信号 |")
        lines.append("|---|---:|---:|---:|---:|---|")
        for r in active[:8]:
            tag = ""
            if r['reversal']: tag = "🔄拐点"
            elif r['sustained']: tag = f"🔥连{r['streak']}天"
            vol_display = f"{r['vol_icon']}{r['avg_vol']:.2f}" if r['avg_vol'] > 0 else ""
            lines.append(f"| {r['name']} | {r['slope']:.2f} | {r['pct_3d']:+.1f}% | {r['pct_5d']:+.1f}% | {vol_display} | {tag} |")
    else:
        lines.append("\n📈 趋势板块: 无（强度均<1.0）")

    if reversals:
        # 2026-09-04 去重：斜率≥1.0 的板块已在趋势表展示（且带🔄拐点标签），
        # 拐点表只保留趋势表之外的，避免两表前几行完全重复（当日 19:00 用户反馈）
        outside = [r for r in reversals if r['slope'] < 1.0]
        lines.append(f"\n🔄 拐点信号（前弱转强，趋势表外共{len(outside)}个）:")
        lines.append("| 板块 | 强度 | 3日 |")
        lines.append("|---|---:|---:|")
        for r in outside[:5]:
            lines.append(f"| {r['name']} | {r['slope']:.2f} | {r['pct_3d']:+.1f}% |")

    return lines

# ── 3. S10 动量 ─────────────────────────────────────────────

def build_s10_momentum(conn=None):
    """S10池动量排名"""
    lines = []
    s10_results = []
    for code in S10_CODES:
        k = lgdb.fetch_klines(code, limit=20)
        if k is not None and len(k['closes']) >= 15:
            closes = k['closes']
            slope = calc_weighted_slope(closes)
            s10_results.append((code, S10_NAMES.get(code, code), slope, closes[-1]))

    s10_results.sort(key=lambda x: -x[2])
    buyable = [r for r in s10_results if r[2] >= 0.085]
    watch = [r for r in s10_results if 0 <= r[2] < 0.085]

    lines.append(f"\n🏆 S10动量排名:")
    # 2026-08-31 格式修复：直出 markdown 表格（空格对齐行会被合并器逐行拆成假表格，行间夹空行）
    lines.append("| 名称 | 斜率 | 现价 | 状态 |")
    lines.append("|---|---:|---:|---|")
    if buyable:
        for code, name, slope, price in buyable[:3]:
            hold = " ← 持仓" if code == '160723' else ""
            prem = " ⚠️溢价" if code in PREMIUM_SENSITIVE and slope > 0.1 else ""
            lines.append(f"| {name} | {slope:.3f} | {price:.3f} | 可买{prem}{hold} |")
    for code, name, slope, price in watch[:3]:
        lines.append(f"| {name} | {slope:.3f} | {price:.3f} | 待观察 |")

    return lines

# ── 4. 新闻支撑（全量） ─────────────────────────────────────

def fetch_miniflux_entries(hours=24, limit=500):
    """分页拉近 hours 小时条目。

    注意（2026-08-13 审计确认）：Miniflux `after` 参数过滤的是 **published_at**
    （区分性测试：after=22:12 时 created_at=22:14 晚于 after 但返回 0 条），
    不是 created_at。但因 trigger trg_clamp_future_pub 已消除未来时间污染
    （published_at > created_at 时自动钳制），published_at 与 created_at 近24h
    窗口基本一致，用 after 即"近24h发布"的新闻，语义正确。
    """
    entries = []
    after = int(time.time()) - hours * 3600
    offset = 0
    while True:
        url = f"{MINIFLUX_URL}?after={after}&limit=200&offset={offset}&order=id&direction=desc"
        req = urllib.request.Request(url, headers={"X-Auth-Token": MINIFLUX_TOKEN})
        resp = urllib.request.urlopen(req, timeout=20)
        data = json.loads(resp.read().decode())
        batch = data.get("entries", [])
        if not batch:
            break
        entries.extend(batch)
        if len(batch) < 200:
            break
        offset += 200
        if len(entries) >= limit:
            break
    return entries

def build_news_support(conn=None):
    """从Miniflux拉近24h新闻，匹配热点板块"""
    lines = []
    try:
        entries = fetch_miniflux_entries(hours=24, limit=500)

        # 过滤：只保留财经/新闻类feed，过滤社交类
        feed_filter = ['财经','新闻','华尔街','宏观','期货','证券','股票','基金',
                       '市场','经济','金融','投资','行业','政策','国际']
        titles = []
        seen_titles = set()
        for e in entries:
            created = e.get("created_at", "")[:16]
            feed_title = e.get("feed", {}).get("title", "")
            # 跳过社交类feed
            if any(kw in feed_title for kw in ['微博','小红书','抖音','视频','美女','娱乐']):
                continue
            # 标题包含财经关键词 或 来自财经feed
            title = e.get("title", "")
            is_finance = any(kw in feed_title for kw in feed_filter) or \
                         any(kw in title for kw in ['黄金','原油','A股','美股','期货','基金',
                                                     '市场','经济','政策','央行','板块'])
            if not is_finance:
                continue
            if title in seen_titles:
                continue
            # 归一化空白：新闻标题内嵌双空格会被合并器误判为对齐表格行（2026-08-31 格式修复）
            title = re.sub(r"\s+", " ", title).strip()
            if len(title) > 8 and any(
                title in seen_title or seen_title in title
                for seen_title in seen_titles
            ):
                continue
            seen_titles.add(title)
            titles.append({'title': title, 'feed': feed_title, 'time': created})
        if not titles:
            lines.append("\n📰 今日无财经新闻")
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
                    matched.append((sector, title, t['feed'], t['time']))
                    break

        if matched:
            lines.append(f"\n📰 新闻 → 板块关联 (近24h {len(titles)}条匹配{len(matched)}条):")
            seen_sectors = set()
            for sector, title, feed, t in matched[:10]:
                if sector not in seen_sectors:
                    lines.append(f"  {sector}: {title[:45]} [{t[5:16]}]")
                    seen_sectors.add(sector)
                else:
                    lines.append(f"    → {title[:40]} [{t[5:16]}]")
        else:
            lines.append("\n📰 今日新闻未匹配到热点板块")

    except Exception as e:
        log.warning(f"新闻采集异常: {e}")
        lines.append(f"\n📰 新闻: 采集失败 ({e})")

    return lines

# ── 5. 持仓状态 ──────────────────────────────────────────────

def build_holdings(conn=None):
    lines = []
    holdings = lgdb.fetch_holdings_for_report()

    if holdings:
        lines.append(f"\n💼 持仓:")
        for code, name, qty, cost, peak, drawdown, stop_loss, original_cost in holdings:
            cur, _ = get_current_price(code)
            cur = cur or cost
            pnl = (cur / cost - 1) * 100 if cost > 0 else 0
            urg = " 🔴止损线" if pnl < -5 else (" 🟡警惕" if pnl < -3 else "")
            lines.append(f"  {name}({code}) {qty}股 @{cost:.3f}→{cur:.3f} {pnl:+.2f}%{urg}")
    else:
        lines.append(f"\n💼 持仓: 空仓")

    return lines

# ── 主流程 ───────────────────────────────────────────────────

def generate_report():
    lines = []
    today = datetime.now().strftime("%Y-%m-%d")
    lines.append(f"📊 每日复盘 v6 · {today}")
    lines.append("━" * 40)

    # 1. 大盘全景
    lines.extend(build_market_overview())

    # 2. 板块趋势排序
    lines.extend(build_sector_trend())

    # 3. S10动量
    lines.extend(build_s10_momentum())

    # 4. 新闻支撑
    lines.extend(build_news_support())

    # 5. 持仓
    lines.extend(build_holdings())

    return "\n".join(lines)

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=os.path.expanduser(TSP_HOME + "/scripts/trading/logs"), log_name="daily-board-review-v6.log")
    print(generate_report())
