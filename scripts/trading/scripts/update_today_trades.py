#!/usr/bin/env python3
"""更新交易记录+账户快照（不再写 user_holdings — 持仓由 holdings_manager.py 统一管理）"""
from db import get_conn
import datetime
from datetime import date

today = date.today().isoformat()


def record_trade(conn, trade_date, trade_time, code, name, action, qty, price, amount, fee, tax, note, now):
    conn.execute(
        "INSERT INTO user_trades (trade_date, trade_time, code, name, action, qty, price, amount, fee, tax, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (trade_date, trade_time, code, name, action, qty, price, amount, fee, tax, note, now)
    )


def main():
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    with get_conn() as conn:
        # ── 1. 记录创新药T交易 ──
        record_trade(conn, today, '10:01', '159622', '创新药ETF东财', '卖出', 14900, 1.153, 17179.70, 5.0, 8.59, 'T操作卖出，成本1.074', now)
        record_trade(conn, today, '14:51', '159622', '创新药ETF东财', '买入', 14900, 1.147, 17090.30, 5.0, 0.0, 'T操作买回', now)

        # ── 2. 记录中兴通讯卖出 ──
        record_trade(conn, today, '15:00', '000063', '中兴通讯', '卖出', 400, 39.45, 15780.0, 5.0, 7.89, '清仓，亏损206元出局', now)

        # ── 3. 账户快照（若已存在则更新） ──
        conn.execute(
            "INSERT OR REPLACE INTO user_account_daily (date, total_asset, cash, position_value, position_ratio, daily_pnl, cumulative_pnl, note) VALUES (?,?,?,?,?,?,?,?)",
            (today, 69128.88, 5275.88, 18852.0, 27.3, 728.4, -1135.05, '创新药T赚~70元, 中兴清仓亏206, 含理财总市值63,852(理财~45,000)')
        )

    print(f'✅ 交易记录已写入')
    print(f'  - 创新药卖出 14900@1.153 → 买入 14900@1.147 (T赚~70元)')
    print(f'  - 中兴通讯清仓 400@39.45 (亏206元)')
    print(f'✅ 账户快照: 总资产69,128.88 当日盈亏+728.40')
    print(f'⚠️ 持仓未更新 — 请用 holdings_manager.py 手动确认持仓')


if __name__ == '__main__':
    main()
