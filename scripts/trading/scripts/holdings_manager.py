#!/usr/bin/env python3
"""
持仓快照：以银河App截图为准的持仓维护
用法：
  python holdings_manager.py set 2026-07-09     # 设置今天为空仓
  python holdings_manager.py set 2026-07-09 --add 518880 黄金ETF 5000 8.60
  python holdings_manager.py show 2026-07-09    # 查看某日持仓
  python holdings_manager.py verify              # 从user_trades重算并对比
"""
from db import get_conn
import os
import sys
import argparse
from datetime import date

from config import settings
import logging
from config import setup_logging

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")


def set_empty(as_of_date):
    """标记某日为空仓"""
    with get_conn() as conn:
        conn.execute("DELETE FROM user_holdings WHERE snapshot_date=?", (as_of_date,))


    log.info(f"✅ {as_of_date} 已标记为空仓")


def add_holding(as_of_date, code, name, qty, avg_cost, current_price=0, stop_loss=None):
    """添加/更新单笔持仓

    stop_loss: 止损线，默认 avg_cost * 0.92 (-8%)
    peak_price: 高点价，默认 avg_cost (建仓当天没浮盈)
    """
    with get_conn() as conn:
        # 先删旧记录
        conn.execute("DELETE FROM user_holdings WHERE snapshot_date=? AND code=?", (as_of_date, code))
        # 加新的
        mv = qty * current_price if current_price else qty * avg_cost
        pnl = qty * (current_price - avg_cost) if current_price else 0
        pnl_pct = (current_price / avg_cost - 1) * 100 if avg_cost > 0 and current_price else 0
        # 关键防护：止损线和 peak 不能是 0，否则实盘 intraday_alert 判定 cur<stop=0 永不触发
        if stop_loss is None:
            stop_loss = round(avg_cost * 0.92, 4)
        peak_price = max(avg_cost, current_price or avg_cost)
        conn.execute("""
            INSERT INTO user_holdings 
            (snapshot_date, code, name, qty, avg_cost, current_price, market_value, unrealized_pnl, unrealized_pct, peak_price, stop_loss, original_cost)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (as_of_date, code, name, qty, avg_cost, current_price, mv, pnl, pnl_pct, peak_price, stop_loss, avg_cost))


    log.info(f"✅ {as_of_date} +{code} {name} {qty}股@{avg_cost:.3f} 止损{stop_loss:.3f} peak{peak_price:.3f}")


def show(as_of_date):
    """查看某日持仓"""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT code, name, qty, avg_cost, current_price, market_value, unrealized_pnl, unrealized_pct
            FROM user_holdings WHERE snapshot_date=? ORDER BY code
        """, (as_of_date,)).fetchall()

    
    log.info(f"=== {as_of_date} 持仓 ===")
    if not rows:
        log.info("  空仓")
        return
    for r in rows:
        log.info(f"  {r[0]} {r[1]:<10} {r[2]}股 成本{r[3]:.3f} 现价{r[4]:.3f} 市值{r[5]:.0f} 浮盈{r[6]:+.0f}({r[7]:+.2f}%)")


def verify(as_of_date):
    """从user_trades重算 vs user_holdings快照"""
    from rebuild_holdings import rebuild_holdings
    
    computed = rebuild_holdings(as_of_date)
    with get_conn() as conn:
        actual = {r[0]: {'name': r[1], 'qty': r[2], 'avg_cost': r[3]} 
                  for r in conn.execute(
                      "SELECT code, name, qty, avg_cost FROM user_holdings WHERE snapshot_date=?",
                      (as_of_date,)
                  ).fetchall()}

    
    all_codes = set(computed.keys()) | set(actual.keys())
    log.info(f"=== {as_of_date} 一致性校验 ===")
    
    if not all_codes:
        log.info("  ✅ 双方都空仓，一致")
        return True
    
    mismatch = []
    for code in sorted(all_codes):
        c = computed.get(code, {})
        a = actual.get(code, {})
        c_qty = c.get('qty', 0)
        a_qty = a.get('qty', 0)
        if c_qty != a_qty:
            mismatch.append((code, c.get('name') or a.get('name'), c_qty, a_qty))
    
    if mismatch:
        log.warning(f"  ⚠️ 发现 {len(mismatch)} 处不一致：")
        log.info(f"    {'代码':<8} {'名称':<12} {'交易算出':>10} {'快照':>8}")
        for m in mismatch:
            log.info(f"    {m[0]:<8} {m[1]:<12} {m[2]:>10} {m[3]:>8}")
        log.warning(f"\n  💡 通常原因：user_trades 缺失历史买/卖记录。")
        log.warning(f"     建议：以银河App截图为准，用 add_holding 手动修正快照。")
        return False
    else:
        log.info(f"  ✅ {len(all_codes)} 只持仓完全一致")
        return True


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="holdings-manager.log")
    parser = argparse.ArgumentParser()
    parser.add_argument('cmd', choices=['set', 'show', 'verify', 'add'])
    parser.add_argument('date', help='YYYY-MM-DD or "today"')
    parser.add_argument('--code', help='股票代码')
    parser.add_argument('--name', help='股票名称')
    parser.add_argument('--qty', type=int, help='股数')
    parser.add_argument('--cost', type=float, help='成本价')
    parser.add_argument('--price', type=float, default=0, help='当前价')
    parser.add_argument('--stop', type=float, default=None, help='止损线（默认成本价*0.92）')
    args = parser.parse_args()
    
    d = date.today().isoformat() if args.date == 'today' else args.date
    
    if args.cmd == 'set':
        set_empty(d)
    elif args.cmd == 'show':
        show(d)
    elif args.cmd == 'add':
        if not (args.code and args.name and args.qty and args.cost):
            print("需要 --code --name --qty --cost")
            sys.exit(1)
        add_holding(d, args.code, args.name, args.qty, args.cost, args.price, args.stop)
    elif args.cmd == 'verify':
        verify(d)
