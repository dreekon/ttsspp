#!/usr/bin/env python3
"""
S8 原油LOF(160723) 回测 · 尾盘买卖 vs 尾盘买开盘卖
================================================
数据：etf_klines (2017-05-05 ~ 2026-07-29)
策略：S8规则（14日斜率+ATR止损）
输出：JSON → 供LLM汇总
"""

import sqlite3, json, sys, math
from datetime import datetime, timedelta
from collections import defaultdict

DB = '/Users/admin/projects/data/trading_data.db'
CODE = '160723'
NAME = '原油LOF'
SLOPE_PERIOD = 15          # S8使用15日加权
ENTRY_THRESHOLD = 0.15     # 原油单独门槛
SLOPE_CAP = 2.55           # 斜率>2.55不追
COMMISSION_RATE = 0.0005   # 万2.5双边
INITIAL_CAPITAL = 100000   # 初始资金10万

# S8 加权线性回归常量（period=15）
_W = [math.exp(i / 14) for i in range(SLOPE_PERIOD)]
_X = list(range(SLOPE_PERIOD))
_WS = sum(_W)
_WX = sum(_W[i] * _X[i] for i in range(SLOPE_PERIOD))
_WX2 = sum(_W[i] * _X[i] * _X[i] for i in range(SLOPE_PERIOD))
_W_DENOM = _WS * _WX2 - _WX * _WX

def weighted_slope(closes):
    """S8加权线性回归斜率（与s8_live_signal.py一致）"""
    if len(closes) < SLOPE_PERIOD:
        return 0
    y = closes[-SLOPE_PERIOD:]
    wy = sum(_W[i] * y[i] for i in range(SLOPE_PERIOD))
    wxy = sum(_W[i] * _X[i] * y[i] for i in range(SLOPE_PERIOD))
    slope = (_WS * wxy - _WX * wy) / _W_DENOM
    y_mean = wy / _WS
    return slope / y_mean * 100 if y_mean != 0 else 0.0

def get_klines():
    conn = sqlite3.connect(DB)
    rows = conn.execute(
        "SELECT date, open, high, low, close, volume, pctChg FROM etf_klines WHERE code=? ORDER BY date",
        (CODE,)
    ).fetchall()
    conn.close()
    return rows

def calc_slope(prices, window=14):
    """线性回归斜率"""
    n = len(prices)
    if n < window: return 0
    import statistics
    x = list(range(window))
    y = prices[-window:]
    x_mean = statistics.mean(x)
    y_mean = statistics.mean(y)
    num = sum((xi - x_mean) * (yi - y_mean) for xi, yi in zip(x, y))
    den = sum((xi - x_mean) ** 2 for xi in x)
    return num / den if den != 0 else 0

def calc_atr(highs, lows, closes, window=14):
    """ATR计算"""
    n = len(closes)
    if n < window + 1: return 0
    trs = []
    for i in range(1, n):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i-1]),
            abs(lows[i] - closes[i-1])
        )
        trs.append(tr)
    return sum(trs[-window:]) / window

def backtest(mode):
    """
    mode='close_close': 尾盘买卖（close买/close卖）
    mode='close_open':  尾盘买开盘卖（close买/next_open卖）
    """
    klines = get_klines()
    dates = [k[0] for k in klines]
    opens_ = [k[1] for k in klines]
    highs = [k[2] for k in klines]
    lows = [k[3] for k in klines]
    closes = [k[4] for k in klines]
    volumes = [k[5] for k in klines]
    
    capital = INITIAL_CAPITAL
    shares = 0
    trades = []        # 交易记录
    yearly_stats = defaultdict(lambda: {
        'trades': 0, 'wins': 0, 'losses': 0,
        'gross_pnl': 0, 'max_drawdown': 0,
        'peak_capital': 0, 'trade_records': []
    })
    
    in_position = False
    entry_price = 0
    entry_date = ''
    entry_peak = 0
    peak_capital = INITIAL_CAPITAL
    
    for i in range(SLOPE_PERIOD, len(klines)):
        date = dates[i]
        year = date[:4]
        c = closes[i]
        o = opens_[i]
        h = highs[i]
        l = lows[i]
        
        # 计算斜率（S8加权线性回归）
        lookback = closes[max(0, i-SLOPE_PERIOD):i+1]
        slope = weighted_slope(lookback)
        
        # 计算ATR
        look_highs = highs[max(0, i-SLOPE_PERIOD):i+1]
        look_lows = lows[max(0, i-SLOPE_PERIOD):i+1]
        look_closes = closes[max(0, i-SLOPE_PERIOD):i+1]
        atr14 = calc_atr(look_highs, look_lows, look_closes, SLOPE_PERIOD)
        
        if not in_position:
            # 买入信号：斜率>=门槛 且 <上限
            if slope >= ENTRY_THRESHOLD and slope <= SLOPE_CAP and c > 0:
                # 计算可买数量（全仓）
                buy_qty = int(capital / (c * (1 + COMMISSION_RATE)))
                if buy_qty > 0:
                    cost = buy_qty * c * (1 + COMMISSION_RATE)
                    capital -= cost
                    shares = buy_qty
                    entry_price = c
                    entry_date = date
                    entry_peak = c
                    in_position = True
                    
                    trades.append({
                        'date': date, 'type': 'BUY', 'price': c,
                        'shares': buy_qty, 'cost': cost,
                        'capital': capital, 'slope': round(slope, 4),
                        'atr14': round(atr14, 4)
                    })
        else:
            # 更新峰值
            entry_peak = max(entry_peak, c)
            
            # 止损：ATR2倍
            stop_loss = entry_peak - 2 * atr14
            if c < stop_loss:
                # 卖出止损
                if mode == 'close_close':
                    sell_price = c
                else:  # close_open: 用下一天的开盘价
                    if i + 1 < len(klines):
                        sell_price = opens_[i + 1]
                    else:
                        sell_price = c
                
                proceeds = shares * sell_price * (1 - COMMISSION_RATE)
                pnl = proceeds - (shares * entry_price)
                capital += proceeds
                shares = 0
                in_position = False
                
                trades.append({
                    'date': date, 'type': 'SELL(stop)', 'price': sell_price,
                    'shares': 0, 'proceeds': proceeds,
                    'capital': capital, 'pnl': pnl,
                    'slope': round(slope, 4), 'reason': 'stop_loss'
                })
                
                # 统计
                ys = yearly_stats[year]
                ys['trades'] += 1
                if pnl > 0: ys['wins'] += 1
                else: ys['losses'] += 1
                ys['gross_pnl'] += pnl
                ys['trade_records'].append({
                    'entry_date': entry_date, 'exit_date': date,
                    'entry_price': round(entry_price, 3),
                    'exit_price': round(sell_price, 3),
                    'shares': trades[-2]['shares'],
                    'pnl': round(pnl, 2),
                    'return': round(pnl / (trades[-2]['shares'] * entry_price) * 100, 2),
                    'reason': 'stop_loss'
                })
                continue
            
            # 斜率跌破门槛 → 卖出
            if slope < ENTRY_THRESHOLD:
                if mode == 'close_close':
                    sell_price = c
                else:
                    if i + 1 < len(klines):
                        sell_price = opens_[i + 1]
                    else:
                        sell_price = c
                
                proceeds = shares * sell_price * (1 - COMMISSION_RATE)
                pnl = proceeds - (shares * entry_price)
                capital += proceeds
                shares_before = shares
                shares = 0
                in_position = False
                
                trades.append({
                    'date': date, 'type': f'SELL(slope<{ENTRY_THRESHOLD})',
                    'price': sell_price, 'shares': 0,
                    'proceeds': proceeds, 'capital': capital,
                    'pnl': pnl, 'slope': round(slope, 4),
                    'reason': 'slope_exit'
                })
                
                ys = yearly_stats[year]
                ys['trades'] += 1
                if pnl > 0: ys['wins'] += 1
                else: ys['losses'] += 1
                ys['gross_pnl'] += pnl
                ys['trade_records'].append({
                    'entry_date': entry_date, 'exit_date': date,
                    'entry_price': round(entry_price, 3),
                    'exit_price': round(sell_price, 3),
                    'shares': shares_before,
                    'pnl': round(pnl, 2),
                    'return': round(pnl / (shares_before * entry_price) * 100, 2),
                    'reason': 'slope_exit'
                })
                continue
            
            # 每日跟踪峰值资本
            current_value = capital + shares * c
            peak_capital = max(peak_capital, current_value)
            dd = (peak_capital - current_value) / peak_capital * 100
            if dd > yearly_stats[year]['max_drawdown']:
                yearly_stats[year]['max_drawdown'] = dd
            if dd > yearly_stats[year]['peak_capital']:  # reuse field
                yearly_stats[year]['peak_capital'] = peak_capital
    
    # 如果最后还在持仓，平仓
    if in_position:
        final_price = closes[-1]
        if mode == 'close_open':
            final_price = closes[-1]  # 没有下一日开盘，用当日收盘
        proceeds = shares * final_price * (1 - COMMISSION_RATE)
        pnl = proceeds - (shares * entry_price)
        capital += proceeds
        shares = 0
        last_year = dates[-1][:4]
        ys = yearly_stats[last_year]
        ys['trades'] += 1
        if pnl > 0: ys['wins'] += 1
        else: ys['losses'] += 1
        ys['gross_pnl'] += pnl
    
    # 整理统计
    total_pnl = capital - INITIAL_CAPITAL
    total_return = total_pnl / INITIAL_CAPITAL * 100
    total_trades = sum(v['trades'] for v in yearly_stats.values())
    total_wins = sum(v['wins'] for v in yearly_stats.values())
    win_rate = total_wins / total_trades * 100 if total_trades > 0 else 0
    
    # 最大回撤
    max_dd = 0
    peak = INITIAL_CAPITAL
    for k in klines:
        idx = klines.index(k)
        if idx < len(klines):
            date = k[0]
            # 简化：使用最后一个交易日的资本
            pass
    # 更精确的回撤：按日计算
    daily_values = []
    cap = INITIAL_CAPITAL
    sh = 0
    entry_i = -1
    for i in range(SLOPE_PERIOD, len(klines)):
        c = closes[i]
        if not sh and i < len(trades):
            for t in trades:
                if t['date'] == dates[i] and 'BUY' in t.get('type',''):
                    sh = t.get('shares', 0)
                    cap = t['capital']
                    break
        if sh > 0:
            val = cap + sh * c
        else:
            val = cap
        daily_values.append(val)
        peak = max(peak, val)
        dd = (peak - val) / peak * 100
        max_dd = max(max_dd, dd)
    
    # 年化收益
    years_span = (datetime.strptime(dates[-1], '%Y-%m-%d') - datetime.strptime(dates[SLOPE_PERIOD], '%Y-%m-%d')).days / 365.25
    annual_return = ((1 + total_return/100) ** (1/years_span) - 1) * 100 if years_span > 0 else 0
    
    # 汇总每年
    years_sorted = sorted(yearly_stats.keys())
    yearly_summary = []
    for y in years_sorted:
        ys = yearly_stats[y]
        yearly_summary.append({
            'year': y,
            'trades': ys['trades'],
            'wins': ys['wins'],
            'losses': ys['losses'],
            'win_rate': round(ys['wins']/ys['trades']*100, 1) if ys['trades'] > 0 else 0,
            'gross_pnl': round(ys['gross_pnl'], 2),
            'max_drawdown': round(ys['max_drawdown'], 2),
            'trade_records': ys['trade_records']
        })
    
    return {
        'mode': mode,
        'label': '尾盘买卖' if mode == 'close_close' else '尾盘买开盘卖',
        'total_return': round(total_return, 2),
        'annual_return': round(annual_return, 2),
        'total_pnl': round(total_pnl, 2),
        'total_trades': total_trades,
        'win_rate': round(win_rate, 1),
        'max_drawdown': round(max_dd, 2),
        'sharpe': round(total_return / max_dd, 2) if max_dd > 0 else 0,
        'final_capital': round(capital, 2),
        'years': yearly_summary
    }

if __name__ == '__main__':
    r1 = backtest('close_close')
    r2 = backtest('close_open')
    print(json.dumps({'close_close': r1, 'close_open': r2}, ensure_ascii=False, indent=2))
