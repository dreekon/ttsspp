#!/usr/bin/env python3
"""
每日板块持续性复盘报告 v3.0（方案E+完整版）

升级点 vs v2：
1. 四档分级建仓 S/S-/A/观察（距MA20距离判定）
2. 回撤止盈替代固定止盈（从最高点回撤8%/12%/18%）
3. 熊市熔断机制（自动全清+系统待机）
4. 多信号优先级（3日涨幅→MA20距离→同大类只取1）
5. 加仓验证（3日后3条件同时满足）
6. 北向资金+涨停情绪数据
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

import json
import math
import os
import time
import urllib.request, urllib.error
from collections import defaultdict
from datetime import datetime

import logging
from config import setup_logging
from retry_utils import requests_get as _retry_get
import lgdb_reader as lgdb

log = logging.getLogger(__name__)


ETF_MAP_PATH = TSP_HOME + "/scripts/trading-agents/scripts/concept_etf_map.json"

# ── 你的历史成功领域 ──
SUCCESS_DOMAINS = {
    k: v for k, v in [
        ("机器人", (6502, "卧龙电驱")), ("人形机器人", (1581, "雷赛智能")),
        ("机器人概念", (1225, "和而泰")), ("锂电池", (5064, "天赐材料")),
        ("AI硬件", (4114, "英维克")), ("液冷概念", (4114, "英维克")),
        ("光模块", (3136, "中兴通讯")), ("光模块/通信", (3136, "中兴通讯")),
        ("AI算力", (2276, "工业富联")), ("覆铜板", (3612, "彤程新材")),
        ("光刻胶", (3612, "彤程新材")), ("稀土", (814, "北方稀土")),
        ("有色金属", (814, "北方稀土")), ("半导体", (2027, "沃格光电")),
        ("航天航空", (1620, "航天彩虹")), ("军工", (1620, "航天彩虹")),
        ("船舶", (630, "招商南油")),
    ]
}

def load_etf_map():
    try:
        with open(ETF_MAP_PATH) as f:
            data = json.load(f)
        return {item['concept']: {'code': item['etf_code'], 'name': item['etf_name'],
                                  'category': item.get('category',''),
                                  'stocks': [s['name'] for s in item.get('stocks',[])[:3]]}
                for item in data.get('concepts', [])}
    except Exception:
        log.exception('load_etf_map failed')
        return {}

def match_etf(sector_name, etf_map):
    if sector_name in etf_map: return etf_map[sector_name]
    for key, info in etf_map.items():
        if any(k in sector_name for k in key.split('/')): return info
    kw = {
        '医药商业': (None,'医疗ETF 512170'),'生物制品': (None,'创新药ETF 159992'),
        '化学制药': (None,'创新药ETF 159992'),'中药': (None,'中药ETF 159647'),
        '医疗服务': (None,'医疗ETF 512170'),'医疗器械': (None,'医疗ETF 512170'),
        '煤炭开采加工': (None,'煤炭ETF 515220'),'养殖业': (None,'畜牧养殖ETF 516670'),
        '汽车零部件': (None,'智能汽车ETF 515250'),'自动化设备': (None,'机器人ETF 562500'),
        '工程机械': (None,'基建ETF 516970'),'贵金属': (None,'黄金ETF 518880'),
        '有色金属': (None,'有色ETF 512400'),'证券': (None,'证券ETF 512880'),
        '银行': (None,'银行ETF 512800'),'保险': (None,'保险ETF 512070'),
        '半导体': (None,'半导体ETF 512480'),'芯片': (None,'半导体ETF 512480'),
        '光模块': (None,'通信ETF 515880'),'消费电子': (None,'消费电子ETF 159732'),
        '软件开发': (None,'软件ETF 515230'),'游戏': (None,'游戏ETF 159869'),
        '文化传媒': (None,'传媒ETF 512980'),'军工装备': (None,'军工ETF 512660'),
        '军工电子': (None,'军工ETF 512660'),'电机': (None,'智能汽车ETF 515250'),
        '风电设备': (None,'新能源ETF 516160'),'光伏': (None,'光伏ETF 515790'),
    }
    if sector_name in kw: return {'code': kw[sector_name][1].split()[-1] if ' ' in kw[sector_name][1] else '', 'name': kw[sector_name][1], 'category': '', 'stocks': []}
    return None

def check_success_domain(name):
    for key, (pnl, stock) in SUCCESS_DOMAINS.items():
        if key in name or name in key: return {'pnl': pnl, 'stock': stock}
    return None

def get_ma20(code, cursor=None):
    """从 LGDB 日k 查MA20（字段与 daily_kline 同构）"""
    k = lgdb.fetch_klines(code, limit=20)
    if k is None or len(k['closes']) < 20:
        return None, None
    ma20 = sum(k['closes']) / 20
    return ma20, k['latest_date']

def get_etf_ma20_for_sector(sector_name, cursor=None):
    """通过ETF代码反向查MA20"""
    etf_codes = {
        '医药商业':'512170','生物制品':'159992','化学制药':'159992','煤炭开采加工':'515220',
        '养殖业':'516670','汽车零部件':'515250','贵金属':'518880','有色金属':'512400',
        '证券':'512880','半导体':'512480','芯片':'512480','军工装备':'512660',
        '消费电子':'159732','软件开发':'515230','游戏':'159869','保险':'512070',
        '银行':'512800','工程机械':'516970','中药':'159647','自动化设备':'562500',
        '医疗服务':'512170','医疗器械':'512170','光伏':'515790',
    }
    code = etf_codes.get(sector_name)
    if not code: return None, None
    ma20, date = get_ma20(code, cursor)
    return ma20, date

def get_current_price(code):
    prefix = "sh" if code.startswith(('5','6')) else "sz"
    try:
        text = _retry_get(f"http://qt.gtimg.cn/q={prefix}{code}", timeout=10, retries=3)
        if text is None:
            return None, None
        parts = text.split("~")
        if len(parts) > 45:
            return float(parts[3]), float(parts[32])
    except Exception:
        log.exception('get_current_price failed')
        pass
    return None, None

def detect_market_state(cursor, sector_dates):
    """判定大盘状态 + 熔断检查（用跟板块数据一致的时间窗口）"""
    # 只用跟板块数据重叠的日期；远程无 market_klines，用 daily_market(index_code='sh000001')
    min_date = sector_dates[0]
    try:
        rows = [
            (r.get('date'), r.get('close'))
            for r in lgdb.vals(lgdb.TABLE_MARKET)
            if r.get('index_code') == 'sh000001' and str(r.get('date') or '') >= str(min_date)
        ]
        rows.sort(key=lambda r: str(r[0] or ''), reverse=True)
        rows = rows[:20]
    except Exception:
        rows = []
    if len(rows) < 5:
        return "🟡 震荡市(缺数据)", (5,8), (4,6), False

    closes = [r[1] for r in reversed(rows)]
    dates = [r[0] for r in reversed(rows)]

    # 20日均线
    ma20 = sum(closes[-20:])/20 if len(closes)>=20 else closes[-1]
    latest = closes[-1]

    # 5日变化
    sh_5d = (closes[-1]/closes[0]-1)*100

    # 熔断：沪指连续3日跌破20日线 或 5日跌幅超标
    below_ma20_count = sum(1 for c in closes[-3:] if c < ma20) if len(closes)>=3 else 0
    circuit_breaker = (below_ma20_count >= 3) or (sh_5d <= -5)

    if circuit_breaker:
        return "🔴 弱势市 (熔断待机)", (8,12), (6,9), True
    elif sh_5d >= 2:
        return "🟢 强势市", (8,10), (5,7), False
    elif sh_5d <= -2:
        return "🔴 弱势市", (8,12), (6,9), False
    else:
        return "🟡 震荡市", (5,8), (4,6), False

def analyze_sectors(sd, s_thr, a_thr, cursor=None):
    """分析板块 → 四档分级"""
    results = {'S':[], 'S_minus':[], 'A':[], 'watch':[], 'all':[]}

    for name, days in sd.items():
        if len(days) < 3: continue
        ds = sorted(days, key=lambda x: x["date"])
        pct_5d = sum(x["pct"] for x in ds)
        pct_3d = sum(x["pct"] for x in ds[-3:])
        today = ds[-1]["pct"]
        # 额比（当日成交额/5日均成交额；远程无 volume_ratio 列，amount 替代）
        amts = [x.get("vol_ratio", 0) or 0 for x in ds]
        amt_avg = sum(amts) / len(amts) if sum(amts) > 0 else 0
        avg_vol = amts[-1] / amt_avg if amt_avg > 0 else 0
        up_days_3d = sum(1 for x in ds[-3:] if x["pct"]>0)
        up_days_5d = sum(1 for x in ds if x["pct"]>0)

        # 趋势图标
        if up_days_5d>=4 and pct_5d>8: trend, desc = "🔥🔥","强势主线"
        elif up_days_5d>=3 and pct_5d>5: trend, desc = "🔥","持续上涨"
        elif up_days_5d>=2 and pct_5d>0: trend, desc = "🟢","温和上涨"
        elif up_days_5d<=1 and pct_5d<-5: trend, desc = "💥","持续下跌"
        elif up_days_5d<=1 and pct_5d<0: trend, desc = "🔴","弱势"
        else: trend, desc = "⚪","震荡"

        # 量能标注
        if avg_vol==0: vol_s, vol_d = "❓","无量数据"
        elif avg_vol>=1.5: vol_s, vol_d = "🔥🔥","持续放量"
        elif avg_vol>=1.0: vol_s, vol_d = "🔥","量能正常"
        elif avg_vol>=0.7: vol_s, vol_d = "📉","缩量"
        else: vol_s, vol_d = "💀","严重缩量"

        entry = {
            'name':name, 'total':pct_5d, 'pct_3d':pct_3d, 'today':today,
            'last':today, 'up':up_days_5d, 'up_3d':up_days_3d, 'days':ds,
            'avg_vol':avg_vol, 'vol_signal':vol_s, 'vol_desc':vol_d,
            'trend':trend, 'desc':desc,
        }
        results['all'].append(entry)

        # ── 分级过滤（方案E+v3）──
        # 条件1: 3日涨幅>阈值
        if pct_3d < (s_thr[0] if True else a_thr[0]): continue  # 先用S级门槛
        # 条件2: 5日涨幅>0
        if pct_5d <= 0: continue
        # 条件3: 3日中至少2日红盘
        if up_days_3d < 2: continue
        # 条件4: 今日不跌
        if today < 0: continue
        # 条件5: 量能过滤（数据有效时）
        if avg_vol > 0 and avg_vol < 0.8: continue

        # 查距MA20
        ma20, ma_date = get_etf_ma20_for_sector(name, cursor)
        if ma20:
            # 取ETF实时价
            etf_info = match_etf(name, load_etf_map())
            etf_code = etf_info.get('code','') if etf_info else ''
            if etf_code:
                cur_p, _ = get_current_price(etf_code)
                if cur_p:
                    ma20_dist = (cur_p/ma20-1)*100
                    entry['ma20_dist'] = ma20_dist
                    entry['etf_price'] = cur_p
                    entry['etf_ma20'] = ma20

        # 分级
        if pct_3d >= s_thr[0] and pct_5d >= s_thr[1]:
            dist = entry.get('ma20_dist', 99)
            if dist < 3: results['S'].append(entry)
            elif dist < 5: results['S_minus'].append(entry)
            else: results['A'].append(entry)
        elif pct_3d >= a_thr[0] and pct_5d >= a_thr[1]:
            results['A'].append(entry)

    for k in ['S','S_minus','A']:
        results[k].sort(key=lambda x: -x['pct_3d'])
    results['all'].sort(key=lambda x: (-x['up'], -x['total']))
    return results

def get_holdings(cursor=None):
    """从 LGDB 资金流水恢复 v_user_holdings 口径持仓并本地推导成本"""
    return lgdb.fetch_holdings_for_report()

def generate_report():
    etf_map = load_etf_map()

    # 日期 & 板块数据（LGDB 每日板块，按自然日回看最近 5 个有数据日）
    dates = lgdb.fetch_recent_dates(lgdb.TABLE_SECTOR, limit=5)
    if not dates:
        return "❌ 无板块数据，请检查 akshare_collect 采集是否正常"

    dates_asc = sorted(dates)
    date_start, date_end = dates_asc[0], dates_asc[-1]
    today = datetime.now().strftime('%Y-%m-%d')

    # 大盘状态 + 熔断
    market_state, s_thr, a_thr, circuit = detect_market_state(None, dates_asc)

    rows = [
        (d, r.get('sector_name'), r.get('change_pct'), r.get('amount'))
        for d in dates_asc
        for r in lgdb.vals(lgdb.TABLE_SECTOR, d)
    ]
    crows = [
        (d, r.get('concept_name'), r.get('change_pct'), r.get('amount'))
        for d in dates_asc
        for r in lgdb.vals(lgdb.TABLE_CONCEPT, d)
    ]

    sd = defaultdict(list)
    for r in rows: sd[r[1]].append({"date": r[0], "pct": r[2] or 0, "vol_ratio": r[3] or 0})
    cd = defaultdict(list)
    for r in crows: cd[r[1]].append({"date": r[0], "pct": r[2] or 0, "vol_ratio": r[3] or 0})

    sare = analyze_sectors(sd, s_thr, a_thr, None)
    care = analyze_sectors(cd, s_thr, a_thr, None)

    combined = {}
    for lvl in ['S', 'S_minus', 'A']:
        combined[lvl] = sare[lvl] + care[lvl]

    def dedup_signals(signals):
        seen_names = set()
        result = []
        signals.sort(key=lambda x: (-x['pct_3d'], x.get('ma20_dist', 99)))
        for s in signals:
            if s['name'] in seen_names:
                continue
            result.append(s)
            seen_names.add(s['name'])
        return result

    combined['S'] = dedup_signals(combined['S'])
    combined['S_minus'] = dedup_signals(combined['S_minus'])
    combined['A'] = dedup_signals(combined['A'])

    holdings = get_holdings(None)

    # LGDB 无 north_bound 表，hsgt 已停发，按回退策略省略北向行
    north_row = lgdb.fetch_north_bound()

    S8_CODES = ['159915','510300','588000','513100','159941','513030','513520',
                '513310','501225','513290','518880','159985','160723',
                '512890','161716','511880']
    S8_NAMES = {'159915':'创业板','510300':'沪深300','588000':'科创50','513100':'纳指国泰',
                '159941':'纳指广发','513030':'德国ETF','513520':'日经ETF','513310':'中韩半导体',
                '501225':'全球芯片','513290':'纳指生物','518880':'黄金ETF','159985':'豆粕ETF',
                '160723':'原油LOF','512890':'红利低波','161716':'招商双债',
                '511880':'银华日利'}
    s8_raw = []
    for code in S8_CODES:
        k = lgdb.fetch_klines(code, limit=20)
        if k is not None and len(k['closes']) >= 15:
            # 保留旧口径：rows 为新到旧 15 条，供下方 reversed() 使用
            s8_raw.append((code, S8_NAMES.get(code, code), list(reversed(k['closes'][-15:]))))

    lines = []

    # ── 头部 ──
    lines.append("📊 A股每日盘后复盘  " + date_start + " → " + date_end)
    h = f"大盘: {market_state}"
    if north_row:
        h += f"  · 北向: {north_row[1]:+.1f}亿"
    h += f"  · 仓位上限: 30%"
    lines.append(h)
    lines.append("")

    if circuit:
        lines.append("🚨" * 12)
        lines.append("🚨 熊市熔断触发！全部清仓，暂停信号推送15个交易日")
        lines.append("🚨" * 12)
        lines.append("")

    # ── 操作建议 ──
    if not circuit:
        # S级
        if combined['S']:
            lines.append("🌟 S级（建仓30%→验证加至70%）:")
            for s in combined['S'][:3]:
                arrows = "".join("↑" if d["pct"]>0 else "↓" for d in s['days'])
                etf = match_etf(s['name'], etf_map)
                etf_str = f"  ETF:{etf['name']}" if etf else ""
                dist = s.get('ma20_dist', 0)
                phase = "启动期" if dist<3 else ("加速期" if dist<8 else "末期")
                lines.append(f"  · {s['name']}  {s['pct_3d']:+.1f}%→{s['total']:+.1f}% {arrows}  {etf_str}  距MA20:{dist:+.1f}%({phase})")
            lines.append("")

        if combined['S_minus']:
            lines.append("🌟 S-级（建仓20%→验证加至50%）:")
            for s in combined['S_minus'][:3]:
                arrows = "".join("↑" if d["pct"]>0 else "↓" for d in s['days'])
                etf = match_etf(s['name'], etf_map)
                lines.append(f"  · {s['name']}  {s['pct_3d']:+.1f}%→{s['total']:+.1f}% {arrows}  ETF:{etf['name'] if etf else '?'}  距MA20:{s.get('ma20_dist',0):+.1f}%")
            lines.append("")

        if combined['A']:
            lines.append("⭐ A级（建仓15% 不加仓）:")
            for s in combined['A'][:4]:
                arrows = "".join("↑" if d["pct"]>0 else "↓" for d in s['days'])
                etf = match_etf(s['name'], etf_map)
                lines.append(f"  · {s['name']}  {s['pct_3d']:+.1f}%→{s['total']:+.1f}% {arrows}  ETF:{etf['name'] if etf else '?'}")
            lines.append("")

        if not combined['S'] and not combined['S_minus'] and not combined['A']:
            lines.append("今日无S/A级机会")
            lines.append("")

    # ── 持仓 ──
    if holdings:
        lines.append("📋 持仓：")
        for code, name, qty, avg_cost, peak_price, drawdown, stop_loss, original_cost in holdings:
            cur_price, chg = get_current_price(code)
            if cur_price is None: continue
            pnl = (cur_price / (original_cost or avg_cost) - 1) * 100
            if cur_price < stop_loss: st = "🔴止损"
            elif pnl < -5: st = "⚠️接近止损"
            elif pnl < 0: st = "🟡浮亏"
            elif pnl > 0: st = "🟢浮盈"
            else: st = "⚪持平"
            lines.append(f"  · {code} {name}  {qty}股  成本{avg_cost:.3f}→现价{cur_price:.3f}  {chg:+.2f}%  {pnl:+.1f}%  {st}")
        lines.append("")
    else:
        lines.append("📋 持仓：空仓")
        lines.append("")

    # ── S8 动量信号计算 ──
    s8_results = []
    for code, name, closes in s8_raw:
        period = 15
        c = list(reversed(closes))
        x = list(range(period))
        w = [math.exp(i/(period-1)) for i in range(period)]
        ws = sum(w)
        wx = sum(w[i]*x[i] for i in range(period))
        wy = sum(w[i]*c[i] for i in range(period))
        wxx = sum(w[i]*x[i]*x[i] for i in range(period))
        wxy = sum(w[i]*x[i]*c[i] for i in range(period))
        denom = ws*wxx - wx*wx
        if denom == 0:
            continue
        slope = (ws*wxy - wx*wy) / denom
        y_mean = wy / ws
        slope = slope / y_mean * 100 if y_mean != 0 else 0.0
        s8_results.append((code, name, slope, c[-1]))
    s8_results.sort(key=lambda x: -x[2])
    buyable = [r for r in s8_results if r[2] >= 0.085]
    watch = [r for r in s8_results if 0.085 > r[2] >= 0]
    weak_s8 = [r for r in s8_results if r[2] < 0]
    top_slope = s8_results[0][2] if s8_results else 0

    # ── 板块/概念排序 ──
    up_sectors = sorted([s for s in sare['all'] if s['today'] > 0], key=lambda x: -x['today'])[:5]
    down_sectors = sorted([s for s in sare['all'] if s['today'] < 0], key=lambda x: x['today'])[:5]
    up_concepts = sorted([s for s in care['all'] if s['today'] > 0], key=lambda x: -x['today'])[:3]
    down_concepts = sorted([s for s in care['all'] if s['today'] < 0], key=lambda x: x['today'])[:3]

    # ── S8 动量信号（表格）──
    lines.append("| 名称 | 斜率 | 现价 |")
    lines.append("|------|------|------|")
    for code, name, slope, price in buyable[:3]:
        lines.append(f"| {name} | {slope:.2f} | {price:.3f} |")
    for code, name, slope, price in watch[:3]:
        lines.append(f"| {name} | {slope:.2f} | {price:.3f} |")
    for code, name, slope, price in weak_s8[:3]:
        lines.append(f"| {name} | {slope:.2f} | {price:.3f} |")
    if len(weak_s8) > 3:
        lines.append(f"| ... 等{len(weak_s8)}只弱势 | - | - |")
    lines.append("")
    if top_slope >= 0.085:
        lines.append(f"✅ 建议关注: {s8_results[0][1]} 斜率{top_slope:.2f}")
    elif top_slope < 0:
        lines.append("⏸️ 所有ETF斜率负值，空仓等待")
    else:
        lines.append(f"⏸️ 最高斜率{top_slope:.2f}未达阈值，等待")
    lines.append("")

    # ── 板块/概念（表格）──
    sector_rows = []
    for s in up_sectors:
        sector_rows.append((s['name'], f"{s['today']:+.1f}%", "🟢板块领涨"))
    for s in down_sectors:
        sector_rows.append((s['name'], f"{s['today']:+.1f}%", "🔴板块领跌"))
    for s in up_concepts:
        sector_rows.append((s['name'], f"{s['today']:+.1f}%", "🏷️概念领涨"))
    for s in down_concepts:
        sector_rows.append((s['name'], f"{s['today']:+.1f}%", "🏷️概念领跌"))
    if sector_rows:
        lines.append("| 名称 | 涨幅 | 类型 |")
        lines.append("|------|------|------|")
        for name, pct, tag in sector_rows:
            lines.append(f"| {name} | {pct} | {tag} |")
        lines.append("")

    # ── 尾部 ──
    lines.append(f"📌 {datetime.now().strftime('%Y-%m-%d %H:%M')}  ·  同花顺板块+腾讯行情+远程StockDB")

    return "\n".join(lines)


# ── 飞书卡片发送 ──

FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET", "")
FEISHU_CHAT_ID = "oc_0c38a68806cd127f00f2999ee151da44"


def _get_tenant_token():
    """用 app_id + app_secret 获取 tenant_access_token"""
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        return None
    body = json.dumps({
        "app_id": FEISHU_APP_ID,
        "app_secret": FEISHU_APP_SECRET,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("tenant_access_token")
    except Exception:
        log.exception("get_tenant_token failed")
        return None


def _send_feishu_card(md_text, title="板块持续性复盘"):
    """把 markdown 文本以飞书交互卡片形式发送到群聊"""
    import sys
    # 导入卡片工具
    _sys_path = TSP_HOME + "/scripts/trading/scripts"
    if _sys_path not in sys.path:
        sys.path.insert(0, _sys_path)
    try:
        from feishu_card import md_to_card, send_card_openapi
    except ImportError:
        log.warning("feishu_card not available, skip card send")
        return False

    token = _get_tenant_token()
    if not token:
        log.warning("no feishu token, skip card send")
        return False

    ok, resp = send_card_openapi(
        token, FEISHU_CHAT_ID, md_text,
        title=title, template="blue",
        receive_id_type="chat_id", timeout=15,
    )
    log.info(f"feishu card send: ok={ok}")
    return ok


if __name__ == "__main__":
    report = generate_report()
    # 只发飞书卡片，不输出 stdout（避免 cron 重复投递）
    _send_feishu_card(report, title="板块持续性复盘")
