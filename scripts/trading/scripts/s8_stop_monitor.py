#!/usr/bin/env python3
"""
S8 持仓止损监控 · 每5分钟执行
=================================
1. 从 user_holdings 读取最新持仓
2. 腾讯实时API获取当前价
3. 计算高点回撤%
4. 回撤≥5% → 飞书告警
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
from datetime import datetime

sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
from feishu_card_sender import send_card

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from trading_common import fetch_live_prices

DB_PATH = '/Users/admin/projects/data/trading_data.db'

# S8策略ETF池（用于识别哪些持仓是S8策略的）
S8_CODES = [
    '159915','510300','588000','513100','159941','513030','513520',
    '513310','501225','513290','518880','159985','160723','162719',
    '512890','161716','511880',
]

S8_NAMES = {
    '159915':'创业板ETF','510300':'沪深300ETF','588000':'科创50ETF',
    '513100':'纳指ETF国泰','159941':'纳指ETF广发',
    '513030':'德国ETF','513520':'日经ETF','513310':'中韩半导体ETF',
    '501225':'全球芯片LOF','513290':'纳指生物科技ETF',
    '518880':'黄金ETF','159985':'豆粕ETF','160723':'嘉实原油LOF',
    '162719':'石油LOF','512890':'红利低波ETF','161716':'招商双债LOF',
    '511880':'银华日利ETF',
}

# ── 状态持久化 ──
STATE_FILE = os.path.expanduser("~/.hermes/data/s8_stop_monitor.json")

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except:
            pass
    return {'peak_prices': {}, 'last_alert': {}}

def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    json.dump(state, open(STATE_FILE, 'w'), ensure_ascii=False, indent=2)

def main():
    now = datetime.now()
    today = now.strftime('%Y-%m-%d')
    
    # 1. 读user_holdings
    import sqlite3
    conn = sqlite3.connect(DB_PATH)
    
    # 找最新快照
    snapshot = conn.execute("SELECT MAX(snapshot_date) FROM user_holdings").fetchone()[0]
    if not snapshot:
        print("user_holdings 无快照")
        conn.close()
        return
    
    rows = conn.execute(
        "SELECT code, qty, avg_cost, peak_price, current_price, unrealized_pct "
        "FROM user_holdings WHERE snapshot_date=? AND qty>0",
        (snapshot,)
    ).fetchall()
    conn.close()
    
    if not rows:
        print("当前无持仓")
        return
    
    # 2. 找S8策略的持仓
    s8_holds = [r for r in rows if r[0] in S8_CODES]
    if not s8_holds:
        print("无S8策略持仓")
        return
    
    state = load_state()
    peak_prices = state.get('peak_prices', {})
    last_alert = state.get('last_alert', {})
    
    # 3. 获取实时价
    codes = [r[0] for r in s8_holds]
    live = fetch_live_prices(codes)
    live_prices = live.get('prices', {})
    
    if not live_prices:
        print("腾讯API无数据，可能非交易时间")
        return
    
    alerted = False
    
    for r in s8_holds:
        code, qty, cost, peak, cur_price, upct = r
        name = S8_NAMES.get(code, code)
        live_px = live_prices.get(code)
        
        if live_px is None or live_px <= 0:
            continue
        
        # 4. 更新最高价
        saved_peak = peak_prices.get(code, peak or cost)
        current_peak = max(saved_peak, live_px, peak or cost)
        peak_prices[code] = current_peak
        
        # 5. 计算回撤
        dd_pct = (live_px / current_peak - 1) * 100
        
        now_ts = now.strftime('%H:%M')
        live_str = f"实时 {live_px:.3f}"
        
        # 6. 检查止损
        if dd_pct <= -5:
            key = f"{code}_{today}"
            last_alert_time = last_alert.get(key)
            
            # 避免重复告警（同一天同一只只告一次）
            if last_alert_time != today:
                msg = (
                    f"**🔴 S8 持仓止损预警！**\n\n"
                    f"**{name}** ({code})\n"
                    f"买入均价: {cost:.3f}\n"
                    f"最高价: {current_peak:.3f}\n"
                    f"当前价: {live_px:.3f} ({now_ts})\n"
                    f"高点回撤: **{dd_pct:.2f}%**\n"
                    f"盈亏: {(live_px/cost-1)*100:+.2f}%\n\n"
                    f"⚠️ 回撤≥5%，建议手动卖出！"
                )
                send_card(msg, title=f"S8 止损预警 {code}", template="red")
                print(f"🔴 告警: {name} 回撤{dd_pct:.2f}%")
                last_alert[key] = today
                alerted = True
            else:
                print(f"🔴 {name} 回撤{dd_pct:.2f}%（今日已告警，不重复）")
        else:
            pnl = (live_px / cost - 1) * 100 if cost else 0
            print(f"✅ {name} {live_px:.3f} | 回撤 {dd_pct:.2f}% | 盈亏 {pnl:+.2f}%")
    
    # 7. 保存状态
    state['peak_prices'] = peak_prices
    state['last_alert'] = last_alert
    state['updated_at'] = now.isoformat()
    save_state(state)

if __name__ == '__main__':
    main()
