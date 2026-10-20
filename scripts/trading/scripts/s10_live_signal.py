#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S10 合并动量 · 14:50 实时信号
=================================
每天14:50执行：
1. 对全部10只ETF统一斜率门槛 slope ≥ 0.085（与回测s10.py rank_fn一致，无ADX分档）
2. 溢价提示：160723/513100 溢价>10% 不再硬性过滤，改为⚠️提示+历史胜率（回测），交人工决策
3. 按斜率排名取前3，空仓买第1名（斜率>2.55不追）
4. 持仓：ATR2倍止损 / 排名跌出前3切换 / 排名2~3差距>15%切换 / 溢价>10%提示不自动切换
5. 除息日处理：pctChg<-15%标记除息，等比拉升

数据源：LGDB KV（http://10.10.10.15:7899）→ 日k / 每日大盘 / 基金净值 / 资金流水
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

# LGDB 统一读库（与回测同源：日k 字段与 daily_kline 同构）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lgdb_reader as lgdb
from lgdb_writer import build_entry, spec_for

# ── S10 参数 ──
# ── S10 合并动量 · 14:50 实时信号 ──
# S9→S10升级：ETF池从9只扩到10只（贪心留一法+随机采样600组双重验证最优）
# S10组合：159915创业板, 588000科创50, 513100纳指国泰, 513310中韩半导体,
#          501225全球芯片, 513290纳指生物, 518880黄金ETF, 159985豆粕ETF,
#          160723原油LOF, 511880银华日利
# 相对S9：+中韩半导体(513310) +豆粕ETF(159985) -日经ETF(513520) -红利低波(512890)
CODES = [
    '159915',  # 创业板ETF
    '588000',  # 科创50ETF
    '513100',  # 纳指ETF国泰
    '513310',  # 中韩半导体ETF
    '501225',  # 全球芯片LOF
    '513290',  # 纳指生物科技ETF
    '518880',  # 黄金ETF
    '159985',  # 豆粕ETF
    '160723',  # 嘉实原油LOF
    '511880',  # 银华日利ETF
]

# 名称映射
NAMES = {
    '159915': '创业板', '588000': '科创50',
    '513100': '纳指国泰', '513310': '中韩半导体',
    '501225': '全球芯片', '513290': '纳指生物',
    '518880': '黄金ETF', '159985': '豆粕ETF',
    '160723': '原油LOF', '511880': '银华日利',
}

# ── S10 分类ADX参考 ──
# 每个品种用哪个标的的ADX来判断市场状态
# None = 用自身ADX
ADX_REFERENCE = {
    # 🇨🇳 A股类 → 创业板
    '159915': '159915',
    '588000': '159915',
    '511880': '159915',
    # 🇺🇸 跨境美股/全球科技 → 纳指ETF
    '513100': '513100',
    '513290': '513100',
    '501225': '513100',
    '513310': '513100',   # 中韩半导体：半导体全球联动，用纳指
    # 🌍 跨境非美/商品 → 自身
    '159985': None,   # 豆粕ETF：商品，自身
    '160723': None,   # 原油LOF
    '518880': None,   # 黄金ETF
}

# ── 品种单独斜率门槛 ──
# 与回测s10.py一致：无单独门槛（160723/513100 溢价>10% 改为提示，见 PREMIUM_LIMIT）
THRESHOLD_OVERRIDE = {}

# ── 溢价提示（原"溢价过滤"，2026-08-07 改为提示模式）──
# 人工买卖：溢价过高不硬性跳过，改为⚠️提示历史胜率，交人工决策。
# 回测最优=过滤模式（2026-08-07 两轮 swarm gate=PASS）：160723/513100 溢价>10% 过滤 → CAGR 52.74%
#   160723 溢价>10% 后20日胜率23%/均值-6.1%，高溢价买入胜率14.3%（阈值从15%收紧到10% CAGR 46.64%→51.91%）
#   513100 溢价>10% 后20日胜率30%/均值-2.9%（叠加后 CAGR 52.74% 最优）
#   513310/501225 高溢价=强势趋势，不过滤不提示（过度过滤 CAGR 反跌5.2%）
# 实盘按用户决策改为提示模式（不硬性过滤）：CAGR 52.74% 为过滤模式回测收益，
#   提示模式收益未回测，仅展示历史胜率供人工决策。
PREMIUM_LIMIT_CODES = {'160723', '513100'}
PREMIUM_LIMIT_PCT = 10.0

# 溢价>10% 历史胜率提示文案（来源=2026-08-07 回测报告，两轮 swarm gate=PASS）
PREMIUM_HIST_HINTS = {
    '160723': '20日胜率23%/均值-6.1%，买入胜率14.3%',
    '513100': '20日胜率30%/均值-2.9%',
}

# 数据源统一走 LGDB（见 lgdb_reader.py），不再用本地库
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
    """计算量比 = 最新日成交量 / 5日均量（单只ETF口径；市场量比关闭或数据不可得时的回退展示）"""
    if not volumes or len(volumes) < 6:
        return None
    latest_vol = volumes[-1]
    avg_vol_5d = sum(volumes[-6:-1]) / 5  # 最近5天（不含当天）
    if avg_vol_5d <= 0:
        return None
    return latest_vol / avg_vol_5d


# 市场量比开关：True=用两市总成交额算市场量比（用户建议，2026-08-07）；False=回退单只ETF量比
USE_MARKET_VOL_RATIO = True

_MARKET_AMOUNT_CACHE = None  # (dates, amounts_亿) 两市总成交额缓存


def _fetch_market_amounts():
    """按日期聚合两市总成交额（SUM(amount)/1e8 按 date 分组，取最近6个交易日）。
    数据源：LGDB 每日大盘（index_code=sh000001 上证 + sz399001 深证成指，含 amount 列），
    拉全量 vals 后本地按 date 聚合，等价原 SQL。
    返回 (dates升序, amounts_亿升序) 或 None（数据不可得）。"""
    global _MARKET_AMOUNT_CACHE
    if _MARKET_AMOUNT_CACHE is not None:
        return _MARKET_AMOUNT_CACHE
    try:
        ma = lgdb.fetch_market_amounts(days=6)
        if ma is None or len(ma[1]) < 6:
            return None
        _MARKET_AMOUNT_CACHE = (ma[0], ma[1])
        return _MARKET_AMOUNT_CACHE
    except Exception:
        return None


def calc_market_vol_ratio():
    """市场量比 = 最新交易日两市总成交额 / 前5日均值（SUM(amount)/1e8 按 date 分组）。
    数据不可得时返回 None（调用方回退单只ETF量比 calc_vol_ratio）。"""
    ma = _fetch_market_amounts()
    if ma is None:
        return None
    amounts = ma[1]
    if len(amounts) < 6:
        return None
    latest = amounts[-1]
    avg5 = sum(amounts[-6:-1]) / 5  # 最近5天（不含当天）
    if avg5 <= 0:
        return None
    return latest / avg5


def get_adx_threshold(code, momentum):
    """返回该品种的斜率门槛。
    与回测s10.py rank_fn一致：全品种统一 0.085，无ADX分档，无单独斜率门槛。
    返回 (threshold, adx_val, status)。
    (adx_val/status 保留仅用于报告展示市场状态，不参与门槛判定)"""
    # 统一门槛 0.085（与回测一致）
    threshold = 0.085
    status = '统一门槛0.085'
    # 计算ADX仅用于报告展示（不改变门槛）
    ref_code = ADX_REFERENCE.get(code, '159915')
    code_data = momentum.get(code, {})
    if ref_code is None or ref_code == code:
        adx_val = code_data.get('adx')
    else:
        ref_data = momentum.get(ref_code)
        adx_val = ref_data.get('adx') if ref_data else None
    if adx_val is None or adx_val != adx_val:
        adx_val = 25  # 默认展示值
    if adx_val > 25:
        status = f'ADX{adx_val:.0f}↑'
    elif adx_val < 20:
        status = f'ADX{adx_val:.0f}震荡'
    else:
        status = f'ADX{adx_val:.0f}过渡'
    return threshold, adx_val, status


def calc_rank_streak(rank_map, streak_days=15):
    """计算每只ETF当前名次连续天数（streak）。

    只对今天进入候选池（rank_map 存在）的 code 计算：
    - 对全池CODES每只code重新拉原始K线（limit=60+streak_days，历史日排名须按全池口径），不用 load_klines
      （load_klines 已用实时价替换最新close，污染历史口径；这里必须重拉原始数据）
    - 取最近 streak_days 个历史交易日（含昨天=最新K线日；今天=实时价拼接日，不在此列），逐日重算"截至该日"的候选池排名：
      截至该日的 closes 子序列 → adjust_for_ex_dividend 除息调整 →
      weighted_slope(period=15) → slope>=SLOPE_MIN 进入当日候选池，按slope降序排名
    - 今天排名直接用 main() 算好的 rank_map（含实时价，不重算）
    - 从昨天开始往前数，历史每日 rank == 今天 rank 的连续天数 + 1（今天本身）；
      某天不在候选池或 rank 不同 → 停止；历史不足 streak_days 天 → 有多少算多少
    返回 {code: streak}
    """
    if not rank_map:
        return {}
    klines = {}
    for code in CODES:
        k = lgdb.fetch_klines(code, limit=60 + streak_days)
        if k is None:
            return {}
        klines[code] = k

    # 历史日对齐：取全部code的最新日期并统一过滤到该日期为止，
    # 保证同一天内10只都有K线（避免跨日口径漂移）；今天=latest_date
    latest_date = max(str(k['dates'][-1]) for k in klines.values())
    hist = {}
    for code, k in klines.items():
        pairs = [(str(d), c, pc) for d, c, pc in zip(k['dates'], k['closes'], k['pctChgs'])
                 if str(d) <= latest_date]
        hist[code] = {
            'dates': [p[0] for p in pairs],
            'closes': [p[1] for p in pairs],
            'pctChgs': [p[2] for p in pairs],
        }
    first = hist[list(hist)[0]]
    if len(first['dates']) < 2:
        return {}
    # 最近 streak_days 个历史交易日（含昨天=最新K线日；今天=实时价拼接日，不在此列）
    hist_days = first['dates'][max(len(first['dates']) - streak_days, 0):]

    streak = {}
    for code, today_rank in rank_map.items():
        cnt = 1
        for day in reversed(hist_days):
            # 当日候选池：10只截至该日的slope（含除息调整），>=SLOPE_MIN 按slope降序排名
            day_ranks = {}
            for c, h in hist.items():
                sub = [cl for d, cl in zip(h['dates'], h['closes']) if d <= day]
                sub_pct = [pc for d, pc in zip(h['dates'], h['pctChgs']) if d <= day]
                if len(sub) < 15:
                    continue
                s = weighted_slope(adjust_for_ex_dividend(sub, sub_pct), period=15)
                if s is not None and s >= SLOPE_MIN:
                    day_ranks[c] = s
            if not day_ranks:
                break
            ordered = sorted(day_ranks, key=lambda c: -day_ranks[c])
            prev_rank = {c: r + 1 for r, c in enumerate(ordered)}.get(code)
            if prev_rank is None or prev_rank != today_rank:
                break
            cnt += 1
        streak[code] = cnt
    return streak


def load_latest_nav(code, conn=None):
    """读取 LGDB 基金净值最新净值，返回 (date, nav) 或 None"""
    return lgdb.fetch_latest_nav(code)


def calc_premium(price, nav_info):
    """计算溢价率 = (价格 - 净值) / 净值"""
    if nav_info is None or nav_info[1] is None or nav_info[1] <= 0:
        return None
    return (price / nav_info[1] - 1) * 100


def load_klines(code, conn=None, limit=60):
    """读取最近N条日K线（LGDB 日k，含 pct_chg 除息检测, volume 量比）
    如果DB最新日期不是今天，用实时行情替换最新close（使14:50信号反映当日价格）"""
    k = lgdb.fetch_klines(code, limit=limit)
    if k is None:
        return None

    # 实时价拼接：DB最新日期≠今天 → 用实时行情替换最新close
    closes = list(k['closes'])
    highs = list(k['highs'])
    lows = list(k['lows'])
    pctChgs = list(k['pctChgs'])
    volumes = list(k['volumes'])
    dates = list(k['dates'])
    today = datetime.now().strftime('%Y-%m-%d')
    # 统一格式比较：DB日期为 '20260806'（str(int)），today 为 '2026-08-06'，需去掉连字符
    if str(dates[-1]) != today.replace('-', ''):
        rp = fetch_realtime_price(code)
        if rp is not None:
            closes[-1] = rp

    return {
        'closes': closes,
        'highs': highs,
        'lows': lows,
        'pctChgs': pctChgs,
        'volumes': volumes,
        'latest_close': closes[-1],
        'latest_high': highs[-1],
        'latest_date': dates[-1],
    }


def get_current_holding(conn=None):
    """从 LGDB 资金流水恢复 v_user_holdings 口径的当前持仓（min rowid/seq & position_balance>0）。"""
    hold = lgdb.fetch_current_holdings(CODES)
    if not hold:
        return None
    # v_user_holdings 每code只有一条记录，取第一个在池内的
    for code in CODES:
        if code in hold:
            h = hold[code]
            return {
                'code': code,
                'qty': h['qty'],
                'cost': h['price'] or 0.0,
                'peak': h['price'] or 0.0,
                'current': h['price'] or 0.0,
            }
    return None



def _build_ranking_decision(code, name, ranked_codes, candidates, momentum, rank_map=None):
    """统一排名决策逻辑：判断持有/切换/卖出"""
    rank = rank_map.get(code) if rank_map else None
    if rank is None:
        if candidates:
            top_code = ranked_codes[0]
            top_name = NAMES.get(top_code, top_code)
            return f"🔄 切换 → {top_name}（{name}不在候选池）"
        else:
            return f"⏸️ 建议卖出 → {name}（无候选池，空仓等待）"
    
    if rank == 1:
        return f"✅ 持有不动 → {name} 排名第1"
    elif rank <= 3:
        top_code = ranked_codes[0]
        top_name = NAMES.get(top_code, top_code)
        top_slope = momentum[top_code]['slope']
        cur_slope = momentum[code]['slope']
        gap = (top_slope - cur_slope) / max(abs(cur_slope), 0.0001)
        if gap > 0.15:
            return f"🔄 切换 → {top_name}（差距{gap:.0%}>15%）"
        else:
            return f"✅ 持有不动 → {name} 排名第{rank}"
    else:
        top_code = ranked_codes[0]
        top_name = NAMES.get(top_code, top_code)
        return f"🔄 切换 → {top_name}（{name}跌出前3）"


def _build_premium_decision(code, name, ranked_codes, candidates, prem):
    """溢价过高时的提示型决策（不再默认切换/卖出，交人工判断）。

    文案含历史胜率数字（来源=2026-08-07 回测，两轮 swarm gate=PASS）。
    溢价>10% 只提示不强制，人工决策是否买入/卖出。
    """
    top_code = ranked_codes[0] if candidates else None
    hint = PREMIUM_HIST_HINTS.get(code, '')
    if top_code and top_code != code:
        top_name = NAMES.get(top_code, top_code)
        return (f"⚠️ 溢价提示：{name} 溢价{prem:.1f}%>{PREMIUM_LIMIT_PCT:.0f}%（{hint}·回测）\n"
                f"建议人工判断：是否切换 → {top_name}（当前排名第1，溢价过高不自动切换）")
    else:
        return (f"⚠️ 溢价提示：{name} 溢价{prem:.1f}%>{PREMIUM_LIMIT_PCT:.0f}%（{hint}·回测）\n"
                f"建议人工判断：是否卖出（溢价过高不自动卖出）")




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

    # ── 1. 计算10只ETF的15日斜率 ──
    momentum = {}
    adx_cache = {}  # ADX缓存，避免重复计算（如513100被4只引用）

    for code in CODES:
        k = load_klines(code)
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
                'volumes': k['volumes'],  # 供 calc_vol_ratio 回退展示单只ETF量比
            }

    # ── 2.5 读取净值 & 溢价率（实时拉天天基金，回退LGDB）──
    nav_cache = {}
    for code, data in momentum.items():
        # 先试试实时拉天天基金
        nav_info = fetch_realtime_nav(code)
        if nav_info is None:
            # 回退到远程DB缓存
            nav_info = load_latest_nav(code)
        else:
            # 实时拉到的净值，写回 LGDB 基金净值供下次使用
            nav_date, nav_val = nav_info
            try:
                client = lgdb.get_client()
                existing = client.get("基金净值", code, nav_date)
                if not existing:
                    row = {
                        "code": code,
                        "date": nav_date,
                        "nav": nav_val,
                        "acc_nav": None,
                        "source": "eastmoney",
                        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    client.mset([build_entry(spec_for("etf_nav"), row)])
            except Exception:
                pass  # 写回失败不影响主流程
        if nav_info:
            nav_cache[code] = nav_info
        else:
            nav_cache[code] = None

    # ── 3. 获取当前持仓 ──
    holding = get_current_holding()

    if not momentum:
        msg = "❌ 无法获取K线数据，请检查数据源"
        send_card(msg, title="S10 信号", template="red")
        return

    # ── 2. 候选池（按分类ADX确定各品种斜率门槛 + 量比过滤）──
    candidates_raw = []
    for code, d in momentum.items():
        threshold, adx_val, adx_status = get_adx_threshold(code, momentum)
        if d['slope'] >= threshold:
            candidates_raw.append((code, d, threshold, adx_val, adx_status))
    
    candidates_raw.sort(key=lambda x: -x[1]['slope'])
    
    # 候选池：所有斜率≥门槛的ETF全进池；溢价>10%（160723/513100）不再硬性剔除，
    # 改为⚠️提示+历史胜率（用户决策：人工买卖，不自动跳过，见模块级 PREMIUM_HIST_HINTS）
    PREMIUM_FILTER_CODES = {'160723', '513100'}
    PREMIUM_FILTER_PCT = 10.0
    ranked_codes = [c[0] for c in candidates_raw]
    candidates = [(c[0], c[1]) for c in candidates_raw]  # 从 candidates_raw 派生，保持兼容
    rank_map = {c: i + 1 for i, c in enumerate(ranked_codes)}  # O(1)排名查询
    rank_streak = calc_rank_streak(rank_map)  # 当前名次连续天数（仅候选池前5行展示）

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
    lines.append(f"S10 合并动量 · {today}")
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
        elif code in PREMIUM_FILTER_CODES and prem > PREMIUM_FILTER_PCT:
            hint = PREMIUM_HIST_HINTS.get(code, '')
            status = f"⚠️ 溢价{prem_str}>{PREMIUM_FILTER_PCT:.0f}% {hint}·回测"
        elif prem > 5:
            status = f"⚠ 溢价{prem_str}偏高"
        else:
            status = f"✔ 溢价{prem_str}"

        # ADX市场状态提示（使用预计算值，adx_status 已含 ADX 前缀）
        if adx_val is not None:
            status += f" · {adx_status}"
            if adx_val < 20:
                status += f" 门槛{thresh}"

        # 标记当前持仓（仅影响状态列，不影响排名emoji）
        if holding and code == holding['code']:
            status = f"📦 持仓·{status}"
        # 当前名次连续天数（streak）：只对 candidates_raw 前5行生效
        stk = rank_streak.get(code) if rank_streak else None
        if stk is not None:
            status += f" · 第{stk}天" if stk >= 2 else " · 首日"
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
        lines.append("候选池：空（无ETF斜率≥0.085）")

    # ── 决策行 ──
    lines.append("")
    # 市场量比（两市总成交额口径，用户建议）：开关=False 或 daily_market 数据不可得时，
    # 回退展示第1名单只ETF量比（calc_vol_ratio，单只ETF口径·5日均量），并标注回退原因
    market_ratio = calc_market_vol_ratio() if USE_MARKET_VOL_RATIO else None
    if market_ratio is not None:
        ma = _fetch_market_amounts()
        data_date = ma[0][-1] if ma else '?'
        lines.append(f"📊 市场量比：{market_ratio:.2f}（数据至{data_date}，两市总成交额口径，来源 daily_market）")
    else:
        if not USE_MARKET_VOL_RATIO:
            reason = "USE_MARKET_VOL_RATIO=False（回退单只ETF口径）"
        else:
            reason = "daily_market 数据不可得（回退单只ETF口径）"
        top_code = ranked_codes[0] if candidates else None
        if top_code and momentum.get(top_code):
            top_name = NAMES.get(top_code, top_code)
            vr = calc_vol_ratio(momentum[top_code].get('volumes'))
            if vr is not None:
                lines.append(f"📊 {top_name}量比：{vr:.2f}（单只ETF口径·5日均量，{reason}）")
            else:
                lines.append(f"📊 {top_name}量比：N/A（成交量数据不足，{reason}）")
        else:
            lines.append(f"📊 量比：N/A（无候选池，{reason}）")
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
            lines.append(f"🔴 止损信号：{name} 建议卖出（ATR2倍止损触发）")
        elif code in PREMIUM_FILTER_CODES:
            prem = calc_premium(realtime_prices.get(code, cur_price), nav_cache.get(code))
            if prem is not None and prem > PREMIUM_FILTER_PCT:
                # 溢价>阈值：提示型决策（附历史胜率），不自动切换，交人工判断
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
                # 第一名溢价>阈值：不自动跳过，但醒目提示+历史胜率，交人工决策是否买入
                top_prem = calc_premium(top_cur_price, nav_cache.get(top_code))
                if top_code in PREMIUM_FILTER_CODES and top_prem is not None and top_prem > PREMIUM_FILTER_PCT:
                    hint = PREMIUM_HIST_HINTS.get(top_code, '')
                    # 高溢价第一名：保持不跳过+提示（任务书要求），主文案中性化（不自动挂单，交人工决策）
                    lines.append(f"🟡 候选：{top_name} 斜率{top_slope:.4f} 现价{top_cur_price:.3f}（溢价{top_prem:.1f}%>{PREMIUM_FILTER_PCT:.0f}%，不建议追高）")
                    lines.append(f"⚠️ 溢价过高：{hint}·回测，不自动挂单，建议人工决策是否买入")
                else:
                    lines.append(f"🟢 建议买入：{top_name} 斜率{top_slope:.4f} 现价{top_cur_price:.3f}")
                    lines.append("⏰ 14:55 挂单买入，尾盘急跌>1%取消")
            else:
                lines.append(f"⏸️ 空仓等待（第1名{top_name}斜率{top_slope:.4f}>{SLOPE_MAX_BUY}，不追）")
        else:
            lines.append("⏸️ 空仓等待（无候选池）")

    lines.append("")
    lines.append("---")
    lines.append("📋 交易策略")
    lines.append("1. 候选池：全10只统一斜率门槛≥0.085（与回测s10.py一致，无ADX分档）")
    lines.append("2. 空仓：选第1名，斜率≤2.55买入；斜率>2.55不追")
    lines.append("3. 持仓：ATR2倍止损（peak-2×ATR14，最低保底成本×85%）")
    lines.append("4. 切换：持仓跌出前3 或 排名2~3差距>15% → 切第1名")
    lines.append("5. 执行：14:55挂单，单笔≤15%，尾盘急跌>1%取消当期买入")
    lines.append("6. 溢价提示：160723/513100 溢价>10% → ⚠️提示+历史胜率（回测），不硬性跳过，人工决策")
    lines.append("7. 特例：除息日 pctChg<-15% 等比拉升，不触发止损")
    lines.append("8. 特例：止损当日不买，等次日14:50信号重新评估")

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
        err_msg = f"❌ S10 信号执行异常：{e}"
        print(err_msg)
        import traceback
        traceback.print_exc()
        try:
            send_card(err_msg, title="S10 信号异常", template="red")
        except Exception:
            pass
