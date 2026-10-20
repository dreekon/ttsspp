#!/usr/bin/env python3
"""
重建持仓快照：从 user_trades 交易明细重算持仓，写入 user_holdings_simulated 表
每天15:30收盘后自动运行

算法：先进先出（FIFO）
- 买入 → 加仓，按加权均价重算成本
- 卖出 → 减仓，从最早的买入批次开始扣减
- qty=0 → 从持仓表中删除（对应批次完全卖出）

注意：user_holdings 表只由截图确认流程（holdings_manager.py）写入，
此脚本只读写 user_holdings_simulated 表。
"""
import os
import sys
from datetime import datetime, date
from collections import defaultdict, deque
from db import get_conn

from config import settings


def rebuild_holdings(as_of_date=None):
    """
    从 user_trades 重算指定日期收盘后的持仓。
    as_of_date: 'YYYY-MM-DD' 格式，默认今天
    返回持仓字典 {code: {name, qty, avg_cost, ...}}
    """
    if as_of_date is None:
        as_of_date = date.today().isoformat()
    
    with get_conn() as conn:
        c = conn.cursor()
    
    # 获取截至该日的所有交易（按时间排序）
        trades = c.execute("""
            SELECT trade_date, trade_time, code, name, action, qty, price, amount, fee, tax
            FROM user_trades
            WHERE trade_date <= ?
            ORDER BY trade_date, trade_time
        """, (as_of_date,)).fetchall()
    
    # 仓位追踪: {code: {name, batches: deque([(qty, cost_price)]), total_qty, total_cost}}
    # batches 存每一批买入的(余量, 买入单价)
        positions = defaultdict(lambda: {
            'name': '',
            'batches': deque(),
            'total_qty': 0,
            'total_cost': 0.0,
        })
    
        for t in trades:
            trade_date, trade_time, code, name, action, qty, price, amount, fee, tax = t
            pos = positions[code]
            pos['name'] = name
        
            if action == '买入':
            # 记录这一批
                pos['batches'].append([qty, price])
                pos['total_qty'] += qty
                pos['total_cost'] += amount
        
            elif action == '卖出':
                pos['total_qty'] -= qty
            # 净成本法：卖出用净收入（扣手续费+印花税），买入用成交金额（不含手续费）
                net_proceeds = amount - fee - (tax or 0)
                pos['total_cost'] -= net_proceeds
                if pos['total_qty'] < 0:
                    pos['total_qty'] = 0
    
    # 生成持仓快照
        result = {}
        for code, pos in positions.items():
            if pos['total_qty'] > 0:
                avg_cost = round(pos['total_cost'] / pos['total_qty'], 3) if pos['total_qty'] > 0 else 0
                result[code] = {
                    'name': pos['name'],
                    'qty': pos['total_qty'],
                    'avg_cost': avg_cost,
                    'total_cost': round(pos['total_cost'], 2),
                }
    

    return result


def save_holdings_snapshot(as_of_date=None):
    """重算持仓并写入 user_holdings_simulated 表"""
    if as_of_date is None:
        as_of_date = date.today().isoformat()
    
    with get_conn() as conn:
        c = conn.cursor()
    
    # 确保 user_holdings_simulated 表存在（结构与 user_holdings 一致）
        c.execute("""
            CREATE TABLE IF NOT EXISTS user_holdings_simulated (
                snapshot_date TEXT,
                code TEXT,
                name TEXT,
                qty INTEGER,
                avg_cost REAL,
                current_price REAL DEFAULT 0,
                market_value REAL DEFAULT 0,
                unrealized_pnl REAL DEFAULT 0,
                unrealized_pct REAL DEFAULT 0,
                peak_price REAL,
                stop_loss REAL,
                original_cost REAL,
                PRIMARY KEY (snapshot_date, code)
            )
        """)
    
    # 先删该日旧数据（如果有）
        c.execute("DELETE FROM user_holdings_simulated WHERE snapshot_date=?", (as_of_date,))
    
    # 重算
        positions = rebuild_holdings(as_of_date)
    
    # 写回 - 尝试从数据库获取最新收盘价
        for code, pos in positions.items():
        # 查etf_klines最新收盘价
            last_close = c.execute(
                "SELECT close FROM etf_klines WHERE code=? ORDER BY date DESC LIMIT 1",
                (code,)
            ).fetchone()
            current_price = last_close[0] if last_close else 0
        
            market_value = round(pos['qty'] * current_price, 2) if current_price > 0 else 0
            unrealized_pnl = round(pos['qty'] * (current_price - pos['avg_cost']), 2) if current_price > 0 else 0
            unrealized_pct = round((current_price / pos['avg_cost'] - 1) * 100, 2) if current_price > 0 and pos['avg_cost'] > 0 else 0
        
            c.execute("""
                INSERT INTO user_holdings_simulated 
                (snapshot_date, code, name, qty, avg_cost, current_price, market_value, unrealized_pnl, unrealized_pct, original_cost)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (as_of_date, code, pos['name'], pos['qty'], pos['avg_cost'], 
                  current_price, market_value, unrealized_pnl, unrealized_pct, pos['avg_cost']))
    

        total = len(positions)

    
    return total


if __name__ == "__main__":
    as_of = sys.argv[1] if len(sys.argv) > 1 else date.today().isoformat()
    count = save_holdings_snapshot(as_of)
    print(f"{as_of} 持仓快照(模拟): {count} 只股票")
    if count > 0:
        pos = rebuild_holdings(as_of)
        for code, p in sorted(pos.items()):
            print(f"  {code} {p['name']} {p['qty']}股 @{p['avg_cost']:.3f}")
    else:
        print("  空仓")
