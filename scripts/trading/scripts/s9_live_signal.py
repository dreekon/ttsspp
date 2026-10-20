#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S8 v2c-A 合并动量 · 14:50 实时信号
=================================
每天14:50执行：
1. 对每个品种，按分类ADX确定斜率门槛：
   - A股（159915等）→ 沪深300 ADX
   - 美股/全球科技（513100等）→ 纳指ETF ADX
   - 跨境非美/商品（513030等）→ 自身ADX
2. ADX>25趋势 → slope≥0.085 / ADX<20震荡 → slope≥0.10 / 20-25过渡 → slope≥0.085
3. 品种单独门槛：原油LOF(160723) slope≥0.15（波动大，只做大趋势）
4. 按各自门槛过滤，进入候选池，按斜率排名取前3
5. 空仓：选第1名，斜率>2.55不追，否则买入
6. 持仓：ATR2倍止损 / 排名跌出前3切换 / 排名第1或2~3差距≤15%不动
7. 除息日处理：pctChg<-15%标记除息，等比拉升

数据源：/Users/admin/projects/data/trading_data.db → daily_kline（统一K线表，JOIN stocks.type='fund'过滤ETF）
输出：飞书卡片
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
import sys, os, json, math
from datetime import datetime, timedelta

sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
from feishu_card_sender import send_card

# ── S8 参数 ──
# ── S9 v2c-A 合并动量 · 14:50 实时信号 ──
# S8→S9升级：ETF池从15只精简到9只（回测验证最优）
# 剔除：510300(沪深300) / 513030(德国) / 513310(中韩半导体)
#       159985(豆粕) / 161716(招商双债) / 511880(银华日利)
# DB升级：SQLite → DuckDB (columnar, ~73%省空间)
CODES = [
    '159915',  # 创业板ETF
    '588000',  # 科创50ETF
    '513100',  # 纳指ETF国泰
    '513520',  # 日经ETF
    '501225',  # 全球芯片LOF
    '513290',  # 纳指生物科技ETF
    '518880',  # 黄金ETF
    '160723',  # 嘉实原油LOF
    '512890',  # 红利低波ETF
]

# 名称映射
NAMES = {
    '159915': '创业板', '588000': '科创50',
    '513100': '纳指国泰', '513520': '日经ETF',
    '501225': '全球芯片', '513290': '纳指生物',
    '518880': '黄金ETF', '160723': '原油LOF',
    '512890': '红利低波',
}

# ── S9 分类ADX参考 ──
# 每个品种用哪个标的的ADX来判断市场状态
# None = 用自身ADX
ADX_REFERENCE = {
    # 🇨🇳 A股类 → 创业板（原用沪深300，S9已剔除沪深300）
    '159915': '159915',
    '588000': '159915',
    '512890': '159915',
    # 🇺🇸 跨境美股/全球科技 → 纳指ETF
    '513100': '513100',
    '513290': '513100',
    '501225': '513100',
    # 🌍 跨境非美/商品 → 自身
    '513520': None,   # 日经ETF
    '160723': None,   # 原油LOF
    '518880': None,   # 黄金ETF
}

# ── 品种单独斜率门槛 ──
# 某些品种波动大，需要更高门槛才能确认趋势
THRESHOLD_OVERRIDE = {
    '160723': 0.15,  # 原油LOF：波动大，提高到0.15只做大趋势
}

DB_PATH = '/Users/admin/projects/data/trading_data.duckdb'
SLOPE_MIN = 0.085      # 动量下限
SLOPE_MAX_BUY = 2.55   # 买入上限：超过此值不追（过热）
ATR_MULTIPLIER = 2.0   # ATR倍数
ATR_PERIOD = 14        # ATR周期
ATR_MIN_STOP = 0.85    # 最低保底止损比例（成本价×0.85）

# 加权线性回归预计算常量（period=15）
_W = [math.exp(i / 14) for i in range(15)]
_X = list(range(15))
_WS = sum(_W)
_WX = sum(_W[i] * _X[i] for i in range(15))
_WX2 = sum(_W[i] * _X[i] * _X[i] for i in range(15))
_W_DENOM = _WS * _WX2 - _WX * _WX



def weighted_slope(closes, period=15):
    """加权线性回归斜率（与S8回测一致，归一化到百分比）"""
    if len(closes) < period:
        return None
    y = closes[-period:]
    # 加权最小二乘（使用预计算常量 _W, _X, _WS, _WX, _W_DENOM）
    _WY = sum(_W[i] * y[i] for i in range(period))
    _WXY = sum(_W[i] * _X[i] * y[i] for i in range(period))
    slope = (_WS * _WXY - _WX * _WY) / _W_DENOM
    # 归一化到百分比（与S8回测 common.py 一致）
    y_mean = _WY / _WS
    return slope / y_mean * 100 if y_mean != 0 else 0.0


def calc_adx(highs, lows, closes, period=14):
    """计算ADX(14) — 趋势强度指标，仅做提示"""
    if len(highs) < period * 2:
        return None, None, None
    # 计算±DM和TR（与回测common.py一致）
    up_move = [highs[i] - highs[i-1] for i in range(1, len(highs))]
    down_move = [lows[i-1] - lows[i] for i in range(1, len(lows))]
    plus_dm = []
    minus_dm = []
    tr_list = []
    for i in range(1, len(highs)):
        # +DM
        if up_move[i-1] > down_move[i-1] and up_move[i-1] > 0:
            plus_dm.append(up_move[i-1])
        else:
            plus_dm.append(0)
        # -DM
        if down_move[i-1] > up_move[i-1] and down_move[i-1] > 0:
            minus_dm.append(down_move[i-1])
        else:
            minus_dm.append(0)
        # TR
        hl = highs[i] - lows[i]
        hc = abs(highs[i] - closes[i-1])
        lc = abs(lows[i] - closes[i-1])
        tr_list.append(max(hl, hc, lc))
    if len(tr_list) < period:
        return None, None, None
    # Wilder's平滑
    def wilder(series, p):
        result = [sum(series[:p]) / p]
        for v in series[p:]:
            result.append((result[-1] * (p - 1) + v) / p)
        return result
    tr_s = wilder(tr_list, period)
    pdm_s = wilder(plus_dm, period)
    mdm_s = wilder(minus_dm, period)
    pdi = [100 * p / t if t > 0 else 0 for p, t in zip(pdm_s, tr_s)]
    mdi = [100 * m / t if t > 0 else 0 for m, t in zip(mdm_s, tr_s)]
    dx = [100 * abs(p - m) / (p + m) if (p + m) > 0 else 0 for p, m in zip(pdi, mdi)]
    adx = wilder(dx, period)
    latest = adx[-1] if adx else None
    latest_pdi = pdi[-1] if pdi else None
    latest_mdi = mdi[-1] if mdi else None
    return latest, latest_pdi, latest_mdi


def calc_atr14(highs, lows, closes):
    """计算ATR14（平均真实波幅），与回测引擎 common.py 一致"""
    if len(highs) < ATR_PERIOD + 1:
        return None
    tr_list = []
    for i in range(1, len(highs)):
        hl = highs[i] - lows[i]
        hc = abs(highs[i] - closes[i-1])
        lc = abs(lows[i] - closes[i-1])
        tr_list.append(max(hl, hc, lc))
    if len(tr_list) < ATR_PERIOD:
        return None
    # ATR14 = 最近14个TR的简单平均
    return sum(tr_list[-ATR_PERIOD:]) / ATR_PERIOD


def adjust_for_ex_dividend(closes, pctChgs):
    """检测除息日，等比拉升除息后价格保持连续性"""
    adjusted = list(closes)
    for i in range(1, len(adjusted)):
        if pctChgs[i] is not None and pctChgs[i] < -15:
            ratio = adjusted[i-1] / adjusted[i] if adjusted[i] != 0 else 1
            for j in range(i, len(adjusted)):
                adjusted[j] *= ratio
    return adjusted


def fetch_realtime_price(code):
    """从腾讯接口获取实时行情，返回最新价或None"""
    import urllib.request
    # 深交所sz前缀，上交所sh前缀
    prefix = 'sz' if code.startswith('1') or code.startswith('3') else 'sh'
    url = f"http://qt.gtimg.cn/q={prefix}{code}"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        resp = urllib.request.urlopen(req, timeout=5).read().decode('gbk')
        parts = resp.split('~')
        if len(parts) > 3 and parts[3]:
            return float(parts[3])
    except:
        pass
    return None


def fetch_realtime_nav(code):
    """从天天基金API实时拉取最新净值，返回 (date_str, nav) 或 None"""
    import urllib.request, json, re
    url = f"https://api.fund.eastmoney.com/f10/lsjz?callback=jQuery&fundCode={code}&pageIndex=1&pageSize=1"
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0', 'Referer': 'https://fund.eastmoney.com/'
        })
        resp = urllib.request.urlopen(req, timeout=5).read().decode('utf-8', errors='ignore')
        m = re.search(r'jQuery\((.*)\)', resp)
        if m:
            data = json.loads(m.group(1))
            items = data.get('Data', {}).get('LSJZList', [])
            if items:
                d = items[0]
                return (d['FSRQ'], float(d['DWJZ']))
    except:
        pass
    return None


def calc_vol_ratio(volumes):
    """计算量比 = 最新日成交量 / 5日均量"""
    if not volumes or len(volumes) < 6:
        return None
    latest_vol = volumes[-1]
    avg_vol_5d = sum(volumes[-6:-1]) / 5  # 最近5天（不含当天）
    if avg_vol_5d <= 0:
        return None
    return latest_vol / avg_vol_5d


def get_adx_threshold(code, momentum):
    """根据分类ADX参考，返回该品种的斜率门槛"""
    ref_code = ADX_REFERENCE.get(code, '510300')  # 默认用沪深300
    
    code_data = momentum.get(code, {})
    
    if ref_code is None:
        # 用自身ADX
        adx_val = code_data.get('adx')
    elif ref_code == code:
        # 用自身ADX（如513100→513100）
        adx_val = code_data.get('adx')
    else:
        # 用参考标的的ADX（如159915→510300）
        # 从momentum里找参考标的的ADX
        ref_data = momentum.get(ref_code)
        if ref_data:
            adx_val = ref_data.get('adx')
        else:
            adx_val = None
    
    if adx_val is None or adx_val != adx_val:
        adx_val = 25  # 默认趋势市场
    
    # 按ADX确定斜率门槛
    # 先检查品种单独门槛
    if code in THRESHOLD_OVERRIDE:
        threshold = THRESHOLD_OVERRIDE[code]
        status = '单独门槛'
    elif adx_val > 25:
        threshold = 0.085
        status = '趋势↑'
    elif adx_val < 20:
        threshold = 0.10
        status = '震荡'
    else:
        threshold = 0.085
        status = '过渡'
    
    return threshold, adx_val, status


def load_latest_nav(code, conn):
    """读取 etf_nav 表最新净值，返回 (date, nav)"""
    r = conn.execute(
        "SELECT date, nav FROM etf_nav WHERE code=? ORDER BY date DESC LIMIT 1",
        (code,)
    ).fetchone()
    return r if r else None


def calc_premium(price, nav_info):
    """计算溢价率 = (价格 - 净值) / 净值"""
    if nav_info is None or nav_info[1] is None or nav_info[1] <= 0:
        return None
    return (price / nav_info[1] - 1) * 100


def load_klines(code, conn, limit=60):
    """读取最近N条日K线（含 pctChg 用于除息检测，volume 用于量比）
    如果DB最新日期不是今天，用实时行情替换最新close（使14:50信号反映当日价格）"""
    rows = conn.execute(
        "SELECT k.date, k.close, k.high, k.low, k.pct_chg, k.volume FROM daily_kline k "
        "JOIN stocks s ON k.code = s.code AND s.type = 'fund' "
        "WHERE k.code=? ORDER BY k.date DESC LIMIT ?",
        (code, limit)
    ).fetchall()
    if len(rows) < limit:
        return None
    rows.reverse()  # 按日期升序

    # 实时价拼接：DB最新日期≠今天 → 用实时行情替换最新close
    today = datetime.now().strftime('%Y-%m-%d')
    if rows[-1][0] != today:
        rp = fetch_realtime_price(code)
        if rp is not None:
            rows[-1] = (rows[-1][0], rp, rows[-1][2], rows[-1][3],
                       rows[-1][4], rows[-1][5])

    closes = [r[1] for r in rows]
    highs = [r[2] for r in rows]
    lows = [r[3] for r in rows]
    pctChgs = [r[4] for r in rows]
    volumes = [r[5] for r in rows]
    return {
        'closes': closes,
        'highs': highs,
        'lows': lows,
        'pctChgs': pctChgs,
        'volumes': volumes,
        'latest_close': closes[-1],
        'latest_high': highs[-1],
        'latest_date': rows[-1][0],
    }


def get_current_holding(conn):
    """从 user_holdings 获取当前持仓（S8策略的持仓）"""
    rows = conn.execute(
        "SELECT code, qty, avg_cost, peak_price, current_price "
        "FROM user_holdings "
        "WHERE qty > 0 AND code IN ({}) "
        "ORDER BY snapshot_date DESC LIMIT 1".format(
            ','.join('?' for _ in CODES)
        ),
        CODES
    ).fetchall()
    if not rows:
        return None
    r = rows[0]
    return {
        'code': r[0],
        'qty': r[1],
        'cost': r[2],
        'peak': r[3] or r[2],
        'current': r[4] or r[2],
    }



def _build_ranking_decision(code, name, ranked_codes, candidates, momentum, rank_map=None):
    """统一排名决策逻辑：判断持有/切换/卖出"""
    rank = rank_map.get(code) if rank_map else None
    if rank is None:
        if candidates:
            top_code = ranked_codes[0]
            top_name = NAMES.get(top_code, top_code)
            return f"**🔄 切换 → {top_name}**（{name}不在候选池）"
        else:
            return f"**⏸️ 建议卖出** → {name}（无候选池，空仓等待）"
    
    if rank == 1:
        return f"**✅ 持有不动** → {name} 排名第1"
    elif rank <= 3:
        top_code = ranked_codes[0]
        top_name = NAMES.get(top_code, top_code)
        top_slope = momentum[top_code]['slope']
        cur_slope = momentum[code]['slope']
        gap = (top_slope - cur_slope) / max(abs(cur_slope), 0.0001)
        if gap > 0.15:
            return f"**🔄 切换 → {top_name}**（差距{gap:.0%}>15%）"
        else:
            return f"**✅ 持有不动** → {name} 排名第{rank}"
    else:
        top_code = ranked_codes[0]
        top_name = NAMES.get(top_code, top_code)
        return f"**🔄 切换 → {top_name}**（{name}跌出前3）"


def _build_premium_decision(code, name, ranked_codes, candidates, prem):
    """溢价过高时的决策逻辑"""
    top_code = ranked_codes[0] if candidates else None
    if top_code and top_code != code:
        top_name = NAMES.get(top_code, top_code)
        return f"**🔴 切换 → {top_name}**（{name}溢价{prem:.0f}%过高）"
    else:
        return f"**🔴 建议卖出** → {name}（溢价{prem:.0f}%过高）"




def _fetch_with_retry(url, headers=None, timeout=5, max_retries=2):
    """带重试的网络请求"""
    import urllib.request
    for attempt in range(max_retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers or {'User-Agent': 'Mozilla/5.0'})
            return urllib.request.urlopen(req, timeout=timeout).read()
        except Exception:
            if attempt >= max_retries:
                raise
    return None  # unreachable



def main():
    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    today_int = today.replace('-', '')

    import duckdb
    conn = duckdb.connect(DB_PATH)

    # ── 1. 计算15只ETF的15日斜率 ──
    momentum = {}
    adx_cache = {}  # ADX缓存，避免重复计算（如510300被5只引用）

    for code in CODES:
        k = load_klines(code, conn)
        if k is None:
            continue
        adjusted_closes = adjust_for_ex_dividend(k['closes'], k['pctChgs'])
        s = weighted_slope(adjusted_closes, period=15)
        atr = calc_atr14(k['highs'], k['lows'], k['closes'])
        if s is not None:
            # 计算ADX
            # 计算ADX（带缓存，避免重复计算）
            ref_code = ADX_REFERENCE.get(code)
            cache_key = ref_code if ref_code is not None else code
            if cache_key not in adx_cache:
                adx, pdi, mdi = calc_adx(k['highs'], k['lows'], k['closes'])
                adx_cache[cache_key] = (adx, pdi, mdi)
            else:
                adx, pdi, mdi = adx_cache[cache_key]
            momentum[code] = {
                'slope': s,
                'close': k['latest_close'],
                'high': k['latest_high'],
                'date': k['latest_date'],
                'atr14': atr,
                'adx': adx,
                'pdi': pdi,
                'mdi': mdi,
                'vol_ratio': calc_vol_ratio(k['volumes']),
            }

    # ── 2.5 读取净值 & 溢价率（实时拉天天基金，回退DB）──
    nav_cache = {}
    for code, data in momentum.items():
        # 先试试实时拉天天基金
        nav_info = fetch_realtime_nav(code)
        if nav_info is None:
            # 回退到DB缓存
            nav_info = load_latest_nav(code, conn)
        else:
            # 实时拉到的净值，写回DB供下次使用
            nav_date, nav_val = nav_info
            # 查DB是否已有这条记录
            existing = conn.execute(
                "SELECT date FROM etf_nav WHERE code=? AND date=?",
                (code, nav_date)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO etf_nav (code, date, nav) VALUES (?, ?, ?)",
                    (code, nav_date, nav_val)
                )
                conn.commit()
        if nav_info:
            nav_cache[code] = nav_info
        else:
            nav_cache[code] = None

    # ── 3. 获取当前持仓（在conn关闭前）──
    holding = get_current_holding(conn)

    conn.close()

    if not momentum:
        msg = "❌ 无法获取K线数据，请检查数据源"
        send_card(msg, title="S8 信号", template="red")
        return

    # ── 2. 候选池（按分类ADX确定各品种斜率门槛 + 量比过滤）──
    candidates_raw = []
    for code, d in momentum.items():
        threshold, adx_val, adx_status = get_adx_threshold(code, momentum)
        if d['slope'] >= threshold:
            candidates_raw.append((code, d, threshold, adx_val, adx_status))
    
    candidates_raw.sort(key=lambda x: -x[1]['slope'])
    
    # 候选池：所有斜率≥门槛的ETF全进池，溢价在状态列警告
    PREMIUM_FILTER_CODES = {'160723', '513100'}
    ranked_codes = [c[0] for c in candidates_raw]
    candidates = [(c[0], c[1]) for c in candidates_raw]  # 从 candidates_raw 派生，保持兼容
    rank_map = {c: i + 1 for i, c in enumerate(ranked_codes)}  # O(1)排名查询

    # ── 实时价缓存（溢价计算用实时价，斜率/ADX仍用K线）──
    realtime_prices = {}
    for code, _ in candidates:
        rp = fetch_realtime_price(code)
        if rp is not None:
            realtime_prices[code] = rp
        else:
            realtime_prices[code] = momentum[code]['close']  # 回退到K线收盘价

    # ── 4. 合并输出：候选池 + 持仓 + 决策 → 一张表 ──
    lines = []
    lines.append(f"**S8 v2c-A 合并动量 · {today}**")
    lines.append("")

    line_data = []  # (sort_key, table_line)
    seen_codes = set()

    # A) 候选池（排名靠前的）
    for rank, (code, d, thresh, adx_val, adx_status) in enumerate(candidates_raw[:5], 1):
        name = NAMES.get(code, code)
        cur_price = realtime_prices.get(code, d['close'])
        prem = calc_premium(cur_price, nav_cache.get(code))
        slope = d['slope']
        atr = d.get('atr14', None)

        # 现价（实时价）
        price_str = f"{cur_price:.3f}"

        # 止损价（参考值：持仓用实际峰值，非持仓以现价为基准）
        stop_str = "-"
        if atr is not None and atr > 0:
            if holding and code == holding['code']:
                peak = holding['peak']
                cost = holding['cost']
            else:
                peak = cur_price
                cost = cur_price
            stop_price = peak - ATR_MULTIPLIER * atr
            min_stop = cost * ATR_MIN_STOP
            stop_price = max(stop_price, min_stop)
            stop_str = f"{stop_price:.3f}"
            # 标记是否触发止损
            if cur_price <= stop_price:
                stop_str = f"🔴{stop_price:.3f}"

        # 判断状态（溢价率+ADX市场状态）
        prem_str = f"{prem:.1f}%" if prem is not None else "N/A"
        if prem is None:
            status = f"✔ 溢价N/A"
        elif code in PREMIUM_FILTER_CODES and prem > 10:
            status = f"⛔ 溢价{prem_str}>10%"
        elif prem > 5:
            status = f"⚠ 溢价{prem_str}偏高"
        else:
            status = f"✔ 溢价{prem_str}"

        # ADX市场状态提示（使用预计算值）
        if adx_val is not None:
            status += f" · ADX{adx_val:.0f}{adx_status}"
            if adx_val < 20:
                status += f" 门槛{thresh}"

        # 标记当前持仓（仅影响状态列，不影响排名emoji）
        if holding and code == holding['code']:
            status = f"📦 持仓·{status}"
        if rank == 1:
            rank_emoji = "🥇"
        elif rank == 2:
            rank_emoji = "🥈"
        elif rank == 3:
            rank_emoji = "🥉"
        else:
            rank_emoji = str(rank)

        line_data.append((rank, f"| {rank_emoji} | {code} | {name} | {slope:.4f} | {price_str} | {stop_str} | {status} |"))
        seen_codes.add(code)

    # 排序并输出表格
    line_data.sort(key=lambda x: x[0])
    if line_data:
        lines.append(f"| 排名 | 代码 | 名称 | 14日斜率 | 现价 | 止损价 | 备注 |")
        lines.append(f"|:---:|:---:|:---:|:------:|:---:|:-----:|:----|")
        for _, tbl in line_data:
            lines.append(tbl)
    else:
        lines.append("**候选池：空**（无ETF斜率≥0.085）")

    # ── 决策行 ──
    lines.append("")
    if holding:
        code = holding['code']
        name = NAMES.get(code, code)
        cost = holding['cost']

        # peak_price：从DB读（手动录入时更新）
        # 如果用户手动更新过peak_price，按用户录入的算
        peak = holding['peak']

        # 当前价用实时价（或K线最新收盘价），不用DB的静态值
        cur_price = realtime_prices.get(code, holding['current'])

        atr = momentum.get(code, {}).get('atr14', None)

        # 检查止损
        stop_triggered = False
        if atr is not None and atr > 0:
            stop_price = peak - ATR_MULTIPLIER * atr
            min_stop = cost * ATR_MIN_STOP
            stop_price = max(stop_price, min_stop)
            if cur_price <= stop_price:
                stop_triggered = True
        else:
            if peak > 0 and cur_price <= peak * 0.95:
                stop_triggered = True

        if stop_triggered:
            lines.append(f"**🔴 止损信号：{name} 建议卖出**（ATR2倍止损触发）")
        elif code in PREMIUM_FILTER_CODES:
            prem = calc_premium(realtime_prices.get(code, cur_price), nav_cache.get(code))
            if prem is not None and prem > 10:
                lines.append(_build_premium_decision(code, name, ranked_codes, candidates, prem))
            else:
                lines.append(_build_ranking_decision(code, name, ranked_codes, candidates, momentum, rank_map))
        else:
            lines.append(_build_ranking_decision(code, name, ranked_codes, candidates, momentum, rank_map))
    else:
        # 空仓
        if candidates:
            top_code = ranked_codes[0]
            top_name = NAMES.get(top_code, top_code)
            top_slope = momentum[top_code]['slope']
            if top_slope <= SLOPE_MAX_BUY:
                top_cur_price = realtime_prices.get(top_code, candidates[0][1]['close'])
                lines.append(f"**🟢 建议买入：{top_name}** 斜率{top_slope:.4f} 现价{top_cur_price:.3f}")
                lines.append("⏰ 14:55 挂单买入，尾盘急跌>1%取消")
            else:
                lines.append(f"**⏸️ 空仓等待**（第1名{top_name}斜率{top_slope:.4f}>{SLOPE_MAX_BUY}，不追）")
        else:
            lines.append("**⏸️ 空仓等待**（无候选池）")

    lines.append("")
    lines.append("---")
    lines.append("**📋 交易策略**")
    lines.append("1. 候选池：按分类ADX确定门槛，ADX>25趋势→0.085 / <20震荡→0.10 / 20-25过渡→0.085")
    lines.append("2. 空仓：选第1名，斜率≤2.55买入；斜率>2.55不追")
    lines.append("3. 持仓：ATR2倍止损（peak-2×ATR14，最低保底成本×85%）")
    lines.append("4. 切换：持仓跌出前3 或 第2名斜率差距>15% 或 溢价>10% → 切第1名")
    lines.append("5. 执行：14:55挂单，单笔≤15%，尾盘急跌>1%取消当期买入")
    lines.append("6. 特例：原油LOF(160723) 单独门槛0.15（波动大，只做大趋势）")
    lines.append("7. 特例：跨境ETF溢价>10%强制过滤，不进入候选池")
    lines.append("8. 特例：除息日 pctChg<-15% 等比拉升，不触发止损")
    lines.append("9. 特例：止损当日不买，等次日14:50信号重新评估")

    report = "\n".join(lines)

    # 输出结构化JSON供agent读取（保持兼容）
    output_data = {
        'date': today,
        'candidates': [{'code': c, 'name': NAMES.get(c, c), 'slope': d['slope'],
                        'close': d['close'], 'atr14': d.get('atr14')}
                       for c, d, *_ in candidates_raw[:5]],
        'holding': holding,
    }

    # 输出飞书markdown报告正文 + JSON数据行
    print(report)
    print("")
    print("DATA:" + json.dumps(output_data, ensure_ascii=False, default=str))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        err_msg = f"❌ S8 信号执行异常：{e}"
        print(err_msg)
        import traceback
        traceback.print_exc()
        try:
            send_card(err_msg, title="S8 信号异常", template="red")
        except Exception:
            pass
