#!/usr/bin/env python3
"""
14:45 尾盘操作建议（合并版）
整合: 板块热点扫描 + ETF动量轮动M3信号 + 持仓风控

取代原14:30尾盘决策 + 14:45ETF动量信号两个独立任务

数据源:
  - 腾讯实时行情 (个股/ETF)
  - 同花顺板块实时排行
  - LGDB: 日k / 每日板块 / ETF指数映射 / 资金流水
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
import sys, os, math, json, requests, re, logging
from datetime import datetime, timedelta, date

log = logging.getLogger(__name__)

# 新浪5分钟量价分析
sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
import importlib
sina_5min = importlib.import_module("sina_5min_analysis")
fetch_5min = sina_5min.fetch_5min
describe_volume_price = sina_5min.describe_volume_price

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lgdb_reader as lgdb
from trading_common import (
    get_sectors_realtime, get_market_snapshot, get_holdings_status,
    match_etf_for_sector, check_success_domain, get_realtime,
    compute_holdings_advice, SECTOR_TO_ETF,
    fetch_index_daily, calc_momentum_from_prices, compute_m3_momentum,
    fetch_live_prices, _api_code,
    calc_momentums, get_m3_holdings, calc_risk,
    calc_m3_signal, M3Signal,
)

from config import settings

# ── 配置（从 config.py 集中读取） ──
ETF_CODES = settings.ETF_POOL
_KNOWN_NAMES = settings.KNOWN_NAMES

ETF_NAMES = {}

def load_names():
    global ETF_NAMES
    try:
        ETF_NAMES = {code: lgdb.fetch_kline_name(code) for code in ETF_CODES}
    except Exception:
        log.exception('load_names: 加载ETF名称失败')
        ETF_NAMES = {}

def name_of(code):
    return ETF_NAMES.get(code) or _KNOWN_NAMES.get(code, code)

# ═══════════════════════════════════════════
# 板块分类
# ═══════════════════════════════════════════

def classify_signal(sector, conn=None):
    """板块信号分级 + 分析师级判断：板块连续天数、量价配合、趋势持续性"""
    pct = sector['pct']
    try:
        capital = float(sector['capital_in'])
    except (ValueError, TypeError):
        capital = 0

    # 分析师级判断：板块连续天数、量价配合、趋势持续性
    trend_days = 0
    streak_str = "数据不足"
    vol_price_ok = pct > 0 and capital > 0
    trend_ok = False

    today = date.today().isoformat()
    all_dates = lgdb.fetch_recent_dates(
        lgdb.TABLE_SECTOR,
        "%Y-%m-%d",
        limit=12,
        lookback_days=45,
    )
    dates = [d for d in all_dates if d < today]

    consecutive = 0
    for d in dates:
        data = lgdb.vals(lgdb.TABLE_SECTOR, d)
        rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        row = next((r for r in rows if r.get("sector_name") == sector['name']), None)
        if row and float(row.get("change_pct") or 0) > 0:
            consecutive += 1
        else:
            break
    trend_days = consecutive
    if consecutive >= 2:
        streak_str = f"连涨{consecutive}天"
        trend_ok = True
    elif consecutive >= 1:
        streak_str = f"连涨{consecutive}天"
    else:
        streak_str = "近期无持续"

    # 原始分级
    grade = None
    label = None
    if pct >= 3 and capital > 3:
        grade = 'S'
        label = "🌟 S级"
    elif pct >= 2 and capital > 0:
        grade = 'A'
        label = "⭐ A级"
    elif pct >= 1:
        grade = 'B'
        label = "👀 观察"

    # 分析师综合判断
    if grade == 'S' and trend_ok and vol_price_ok:
        return grade, label, f"🔥 强势{streak_str}，量价配合", {"trend_days": trend_days, "vol_price_ok": True, "trend_ok": True}
    elif grade == 'S' and trend_ok:
        return grade, label, f"👍 强势{streak_str}，资金待确认", {"trend_days": trend_days, "vol_price_ok": vol_price_ok, "trend_ok": True}
    elif grade == 'S':
        return grade, label, f"👀 单日爆发，资金{capital:.1f}亿", {"trend_days": 0, "vol_price_ok": vol_price_ok, "trend_ok": False}
    elif grade == 'A' and trend_ok and vol_price_ok:
        return grade, label, f"🔥 持续{streak_str}，量价配合", {"trend_days": trend_days, "vol_price_ok": True, "trend_ok": True}
    elif grade == 'A' and trend_ok:
        return grade, label, f"👀 {streak_str}，资金{capital:.1f}亿", {"trend_days": trend_days, "vol_price_ok": vol_price_ok, "trend_ok": True}
    elif grade == 'A':
        return grade, label, f"👀 单日上涨，资金{capital:.1f}亿，无持续", {"trend_days": 0, "vol_price_ok": vol_price_ok, "trend_ok": False}
    elif grade == 'B' and trend_ok:
        return grade, label, f"👀 {streak_str}，量价{capital:.1f}亿", {"trend_days": trend_days, "vol_price_ok": vol_price_ok, "trend_ok": True}
    elif grade == 'B':
        return grade, label, f"👀 小幅上涨，观察持续性", {"trend_days": 0, "vol_price_ok": vol_price_ok, "trend_ok": False}

    return None, None, None, None

# ── M3相关函数从 trading_common 导入 ──
#   calc_momentums(), get_m3_holdings(), calc_risk()
#   calc_mobile_stop() 在 trading_common.calc_risk() 内部调用


# ═══════════════════════════════════════════
# 主报告
# ═══════════════════════════════════════════

def generate_report():
    lines = []
    now = datetime.now()
    lines.append("━" * 40)
    lines.append(f"  🌆 14:45 尾盘操作建议 · 整合版")
    lines.append(f"  {now.strftime('%Y-%m-%d %H:%M')}  距收盘~15分钟")
    lines.append("━" * 40)

    # ── 1. 大盘 ──
    m = get_market_snapshot()
    lines.append("\n📊 大盘（距收盘15分钟）:")
    for tag in ['sh', 'sz', 'cy']:
        s = m.get(tag)
        if s:
            lines.append(f"  {s['name']:<5} {s['cur']:.2f} ({s['chg_pct']:+.2f}%)")

    # ── 实时行情（一次性获取，供后续所有模块复用）──
    live = fetch_live_prices(ETF_CODES)

    # ── 1.1 上证指数5分钟量价分析 ──
    try:
        bars = fetch_5min()
        vp_analysis = describe_volume_price(bars)
        lines.append("\n" + vp_analysis)
    except Exception as e:
        lines.append(f"\n⚠️ 5分钟量价分析失败: {e}")

    # ── 1.2 M3 Top3 双重验证：行业指数 + ETF自身量价分析 ──
    try:
        if "error" not in live:
            ETF_NAMES.update(live["names"])
            momentum = calc_momentums(None, live["prices"])
            if momentum:
                ranked = sorted(momentum.items(), key=lambda x: -x[1])
                # 读 LGDB ETF指数映射 拿指数代码
                index_map = {
                    code: row["sina_code"]
                    for code, row in lgdb.fetch_etf_index_map(available_only=True).items()
                    if row.get("sina_code")
                }
                # 按sina_code去重：同一行业指数只分析一次
                seen_sina = set()
                top3 = []
                for c, m in ranked:
                    s = index_map.get(c)
                    if s and s not in seen_sina:
                        seen_sina.add(s)
                        top3.append((c, m, s))
                    if len(top3) >= 3:
                        break
                if top3:
                    vp_lines = []
                    for rank, (code, mom, sina_code) in enumerate(top3, 1):
                        etf_name = name_of(code)
                        try:
                            # 双重验证：
                            # 1) 行业指数量价分析
                            index_bars = fetch_5min(sina_code, 200)
                            index_desc = describe_volume_price(index_bars, name=f"📊 行业指数 {sina_code}")
                            # 2) ETF自身量价分析（用etf代码转新浪格式）
                            etf_prefix = "sh" if code.startswith(("5","6")) else "sz"
                            etf_bars = fetch_5min(f"{etf_prefix}{code}", 200)
                            etf_desc = describe_volume_price(etf_bars, name=f"📈 ETF {code} {etf_name}")
                            # 3) 结论一致性判断
                            index_trend = re.search(r"(尾盘30分钟.*?[+-]?[0-9.]+%)", index_desc)
                            etf_trend = re.search(r"(尾盘30分钟.*?[+-]?[0-9.]+%)", etf_desc)
                            index_up = index_trend and ("拉升" in index_trend.group() or "微涨" in index_trend.group())
                            etf_up = etf_trend and ("拉升" in etf_trend.group() or "微涨" in etf_trend.group())
                            if index_up and etf_up:
                                conclusion = "🔥 结论一致"
                            elif not index_up and not etf_up:
                                conclusion = "🔥 结论一致 (双弱)"
                            else:
                                conclusion = "⚠️ 分歧 (指数与ETF走势不一致)"
                            vp_lines.append(f"\n  {rank}. {etf_name} ({code}) 动量{mom:.4f}")
                            vp_lines.append(f"     {conclusion}")
                            # 指数分析在上，ETF分析在下
                            for line in index_desc.split("\n"):
                                if line.strip():
                                    vp_lines.append(f"    {line.strip()}")
                            for line in etf_desc.split("\n"):
                                if line.strip():
                                    vp_lines.append(f"    {line.strip()}")
                        except Exception as e:
                            vp_lines.append(f"  {rank}. {etf_name} ({code}) — 双重验证失败: {e}")
                        if vp_lines:
                            lines.append("\n" + "═" * 40)
                            lines.append("  🔍 M3 Top3 双重验证（行业指数 vs ETF自身）")
                            lines.append("═" * 40)
                            lines.extend(vp_lines)

    except Exception as e:
        lines.append(f"\n⚠️ M3 Top3双重验证失败: {e}")

    # ── 2. 板块机会 ──
    sectors = get_sectors_realtime()
    hs = get_holdings_status()
    s_level = []
    a_level = []
    for sec in sectors[:20]:
        grade, label, analyst_comment, _ = classify_signal(sec)
        if grade == 'S':
            s_level.append((sec, label, analyst_comment))
        elif grade == 'A':
            a_level.append((sec, label, analyst_comment))

    lines.append("\n" + "═" * 40)
    lines.append("  🎯 今日机会板块")
    lines.append("═" * 40)

    if not s_level and not a_level:
        lines.append("\n❌ 今日无S/A级机会 → 保持持有/观察")

    for sec, label, analyst_comment in s_level[:2]:
        etf = match_etf_for_sector(sec['name'])
        lines.append(f"\n{label} 【{sec['name']}】")
        lines.append(f"  · 涨幅 {sec['pct']:+.2f}%  净流入 {sec['capital_in']}亿")
        lines.append(f"  📊 {analyst_comment}")
        if etf:
            rt = get_realtime(etf['code'])
            if rt:
                lines.append(f"  📈 ETF: {etf['name']} {etf['code']} 现价{rt['cur']:.3f} ({rt['chg_pct']:+.2f}%)")
                lines.append(f"  💰 挂单区间: 14:45-14:55挂 {rt['cur']*0.998:.3f}-{rt['cur']*1.005:.3f}")
                lines.append(f"  🛑 止损: 跌破 {rt['cur']*0.95:.3f} 全清")
            advice = compute_holdings_advice(etf['category'], hs)
            lines.append(f"  📋 {advice['text']}")
            if advice['suggested_pct'] > 0:
                cash = lgdb.fetch_latest_cash_balance()
                amt = cash * advice['suggested_pct'] / 100
                lines.append(f"     → 建议投入 ~{amt:.0f}元")
        sd = check_success_domain(sec['name'])
        if sd:
            lines.append(f"  🏆 历史赚钱方向: {sd['stock']} (+{sd['pnl']}元)")

    if a_level:
        lines.append("\n⭐ A级候选（小仓位试探）:")
        for sec, label, analyst_comment in a_level[:3]:
            etf = match_etf_for_sector(sec['name'])
            etf_str = f"→ {etf['name']} {etf['code']}" if etf else ""
            lines.append(f"  · {sec['name']:<10} {sec['pct']:+.2f}% {analyst_comment} {etf_str}")

    # ── 3. M3动量信号 ──
    lines.append("\n" + "═" * 40)
    lines.append("  📊 M3 ETF动量轮动 · 实时信号")
    lines.append("═" * 40)

    if "error" in live:
        lines.append(f"\n⚠️ 实时行情获取失败: {live['error']}")
    else:
        ETF_NAMES.update(live["names"])
        # 使用统一的 calc_m3_signal（持仓感知），读库由 LGDB 分支完成
        m3_holdings = get_m3_holdings()
        signal = calc_m3_signal(
            None, date.today().isoformat(),
            use_live_prices=live["prices"],
            holdings=m3_holdings,
        )

        if isinstance(signal, dict) and "error" in signal:
            lines.append(f"\n⚠️ M3信号计算失败: {signal['error']}")
        elif isinstance(signal, M3Signal):
            lines.append(f"\n  市场状态: {'弱' if signal.market_state=='weak' else ('震荡' if signal.market_state=='mixed' else '强')} (负动量占比{signal.neg_ratio:.0%})")
            lines.append(f"\n  🏆 Top5:")
            for i, (c, mom) in enumerate(signal.rankings, 1):
                lines.append(f"    {i}. {c} {name_of(c)} (动量{mom:.4f})")

            lines.append(f"\n  📋 信号: {signal.action}")
            lines.append(f"     {signal.reason}")

            m3_holding = next((h for h in m3_holdings if h["code"] in ETF_CODES), None)
            if m3_holding:
                cur_price = live["prices"].get(m3_holding["code"], m3_holding.get("price") or m3_holding["cost"])
                risk = calc_risk(m3_holding, cur_price, m3_holding.get("buy_date"))
                stop_used = min(risk["fixed_stop"], risk["mobile_stop"])
                lines.append(f"\n  🛡️ M3持仓风控: {name_of(m3_holding['code'])}")
                lines.append(f"     成本{risk['cost']:.3f} → 现价{risk['current']:.3f} ({risk['pnl_pct']:+.2f}%)")
                lines.append(f"     固定止损: {risk['fixed_stop']:.3f} | 移动止损: {risk['mobile_stop']:.3f}")
                lines.append(f"     当前止损: {stop_used:.3f}")
                if risk["trim"]:
                    lines.append(f"     ⚠️ 回撤止盈: {risk['trim']} (回落{risk['dd']:.1f}%)")
                if risk["can_add"]:
                    lines.append(f"     📌 加仓条件满足（{risk['add_detail']}）")
                else:
                    lines.append(f"     📌 加仓: 第{risk['days_held']}/{settings.RISK_PARAMS['verify_days']}天")
            else:
                lines.append("\n  ⚠️ 当前无M3持仓")

    # ── 4. 持仓状态 ──
    if not hs['empty']:
        lines.append("\n" + "═" * 40)
        lines.append("  💼 你的持仓动态")
        lines.append("═" * 40)
        for item in hs['items']:
            urgency = ""
            if item['pnl_pct'] < -5:
                urgency = " 🔴 检查止损"
            elif item['pnl_pct'] < -3:
                urgency = " 🟡 警惕"
            lines.append(f"  {item['name']:<10} {item['qty']:>4}股 | {item['cur']:.3f} | {item['pnl_pct']:+.2f}%(总) | 成本{item['avg_cost']:.3f}(T后){urgency}")

    # ── 5. 操作纪律 ──
    lines.append("\n" + "═" * 40)
    lines.append("📋 操作纪律:")
    lines.append("  1. 单笔仓位≤15%（打磨期严格）")
    lines.append("  2. 挂单完成后关软件，别看盘")
    lines.append("  3. 明天9:30再验证是否加仓")
    lines.append("  4. 如果14:30-15:00大盘急跌>1%，取消所有买入")
    lines.append("═" * 40)

    return "\n".join(lines)

if __name__ == "__main__":
    load_names()
    print(generate_report())
