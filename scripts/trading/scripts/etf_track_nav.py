#!/usr/bin/env python3
"""
M3策略每日追踪：实盘 vs 虚盘对比
每天15:10 cron运行，写入 m3_tracking 表

核心逻辑：
  虚盘起点 = 你第一次买M3 ETF时的持仓（同代码、同数量、同成本、同初始值）
  之后虚盘纯规则执行（HOLD/SWITCH/HOLD_EMPTY），不考虑人为因素
  对比 = "同一起跑线，规则vs人"

用法:
  python3 etf_track_nav.py                    # 正常模式，计算今天
  python3 etf_track_nav.py --date 2026-07-10  # 回填指定日期
  python3 etf_track_nav.py --backfill          # 从首次买入回填到今天
"""

import sys, os, math, json
from datetime import datetime, timedelta

import logging
from config import setup_logging

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")

from config import settings

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lgdb_reader as lgdb
from trading_common import (
    fetch_index_daily, calc_momentum_from_prices, compute_m3_momentum,
    fetch_live_prices, _api_code, calc_m3_signal,
)

ETF_CODES = settings.ETF_FULL_LIST
ETF_NAMES = settings.ETF_NAMES


# ═══════════════════════════════════════════
# 实盘数据
# ═══════════════════════════════════════════

def get_real_holdings(conn, on_date):
    """读取用户在某一天的实际M3 ETF持仓"""
    holdings = lgdb.fetch_holdings_asof(on_date)
    for code, h in holdings.items():
        qty = h["qty"]
        cost = h.get("avg_cost") or h.get("price") or 0
        price = h.get("price") or 0
        pnl = ((price - cost) / cost * 100) if cost and cost > 0 else 0
        if code in ETF_CODES and qty > 0:
            return {
                "code": code,
                "qty": qty,
                "cost": cost,
                "value": round(qty * price, 2),
                "pnl_pct": round(pnl, 2) if pnl else 0,
                "price": price,
            }
    return None


# ═══════════════════════════════════════════
# 虚盘引擎（新逻辑）
# ═══════════════════════════════════════════

def get_etf_close(conn, code, on_date, live_prices=None):
    """获取某只ETF在指定日期的最新收盘价或实时价"""
    if live_prices and code in live_prices:
        return live_prices[code]
    rows = lgdb.fetch_kline_rows(code, end=on_date)
    return rows[-1].get("close") if rows else None


def get_last_shadow(conn, on_date):
    """读取最新一条虚盘状态"""
    return lgdb.fetch_latest_m3_tracking(on_date)


def run_shadow(conn, on_date, signal, last_shadow, real_holding=None, live_prices=None):
    """
    虚盘逻辑：
    - 第1天有实盘M3持仓 → 镜像（同代码、同数量、同成本）
    - 之后纯M3规则跑
    """
    action = signal.action
    top1_code = signal.top1_code

    # 第1次：没有历史虚盘
    if last_shadow is None:
        if real_holding is None:
            # 实盘也没有M3持仓 → 虚盘空仓
            return {
                "nav": 0,
                "initial_value": 0,
                "holding_code": None,
                "holding_qty": 0,
                "avg_cost": 0.0,
                "cash": 0,
            }
        # 镜像实盘
        init_val = real_holding["value"]
        return {
            "nav": init_val,
            "initial_value": init_val,
            "holding_code": real_holding["code"],
            "holding_qty": real_holding["qty"],
            "avg_cost": real_holding["cost"],
            "cash": 0,
        }

    # 有历史虚盘，继承状态
    shadow = {
        "nav": last_shadow.get("shadow_nav", 0),
        "initial_value": last_shadow.get("shadow_initial_value", 0),
        "holding_code": last_shadow.get("shadow_holding_code"),
        "holding_qty": last_shadow.get("shadow_holding_qty", 0),
        "avg_cost": last_shadow.get("shadow_avg_cost", 0),
        "cash": last_shadow.get("shadow_cash", 0),
    }

    # 如果虚盘空仓（nav=0），但实盘今天有M3持仓 → 镜像实盘作为新起点
    if shadow["nav"] == 0 and real_holding is not None:
        init_val = real_holding["value"]
        return {
            "nav": init_val,
            "initial_value": init_val,
            "holding_code": real_holding["code"],
            "holding_qty": real_holding["qty"],
            "avg_cost": real_holding["cost"],
            "cash": 0,
        }

    # 执行信号
    if action == "HOLD_EMPTY":
        # 清仓
        if shadow["holding_code"] and shadow["holding_qty"] > 0:
            sell_price = get_etf_close(conn, shadow["holding_code"], on_date, live_prices)
            if sell_price and sell_price > 0:
                shadow["cash"] = round(shadow["cash"] + shadow["holding_qty"] * sell_price, 2)
                shadow["holding_code"] = None
                shadow["holding_qty"] = 0
                shadow["avg_cost"] = 0.0
                shadow["nav"] = shadow["cash"]

    elif action in ("BUY", "SWITCH"):
        # 先卖旧
        if shadow["holding_code"] and shadow["holding_qty"] > 0:
            sell_price = get_etf_close(conn, shadow["holding_code"], on_date, live_prices)
            if sell_price and sell_price > 0:
                shadow["cash"] = round(shadow["cash"] + shadow["holding_qty"] * sell_price, 2)
                shadow["holding_code"] = None
                shadow["holding_qty"] = 0
                shadow["avg_cost"] = 0.0

        # 买新第1名，全仓
        top1_price = get_etf_close(conn, top1_code, on_date, live_prices)
        if top1_price and top1_price > 0:
            total_cash = shadow["cash"]
            qty = int(total_cash / top1_price / 100) * 100
            if qty > 0:
                cost = round(qty * top1_price, 2)
                shadow["cash"] = round(total_cash - cost, 2)
                shadow["holding_code"] = top1_code
                shadow["holding_qty"] = qty
                shadow["avg_cost"] = top1_price
                shadow["nav"] = round(cost + shadow["cash"], 2)
            else:
                shadow["nav"] = total_cash

    elif action == "HOLD":
        # 持有不动，更新净值
        if shadow["holding_code"] and shadow["holding_qty"] > 0:
            cur_price = get_etf_close(conn, shadow["holding_code"], on_date, live_prices)
            if cur_price and cur_price > 0:
                shadow["nav"] = round(shadow["holding_qty"] * cur_price + shadow["cash"], 2)

    return shadow


# ═══════════════════════════════════════════
# 写表
# ═══════════════════════════════════════════

def write_tracking(conn, on_date, signal, real_holding, shadow):
    """写入一行到 m3_tracking（成本数据从 user_holdings 读，不再存于此表）"""
    real_code = real_holding["code"] if real_holding else None
    real_qty = real_holding["qty"] if real_holding else 0
    real_value = real_holding["value"] if real_holding else 0

    shadow_code = shadow.get("holding_code")
    shadow_qty = shadow.get("holding_qty", 0)
    shadow_cost = shadow.get("avg_cost", 0)
    shadow_cash = shadow.get("cash", 0)
    shadow_nav = shadow.get("nav", 0)
    shadow_init = shadow.get("initial_value", 0)

    row = {
        "date": on_date,
        "signal": signal.action,
        "top1_code": signal.top1_code,
        "top1_momentum": signal.top1_momentum,
        "neg_ratio": signal.neg_ratio,
        "real_holding_code": real_code,
        "real_holding_qty": real_qty,
        "real_holding_value": real_value,
        "shadow_nav": shadow_nav,
        "shadow_holding_code": shadow_code,
        "shadow_holding_qty": shadow_qty,
        "shadow_avg_cost": shadow_cost,
        "shadow_cash": shadow_cash,
        "shadow_initial_value": shadow_init,
        "created_at": datetime.now().isoformat(),
    }
    lgdb.get_client().mset([
        {"table": lgdb.TABLE_M3_TRACKING, "keys": [on_date], "value": row},
    ])


# ═══════════════════════════════════════════
# 主流程
# ═══════════════════════════════════════════

def process_date(conn, on_date, use_live_prices=None):
    """处理单个日期：计算信号+实盘+虚盘，写入表"""
    signal = calc_m3_signal(None, on_date, use_live_prices)
    if isinstance(signal, dict) and "error" in signal:
        log.error(f"[{on_date}] ⚠️ M3信号计算失败: {signal['error']}")
        return False

    real = get_real_holdings(None, on_date)
    last_shadow = get_last_shadow(None, on_date)
    shadow = run_shadow(None, on_date, signal, last_shadow, real, live_prices=use_live_prices)

    write_tracking(None, on_date, signal, real, shadow)

    # 打印摘要
    action_icon = {"HOLD": "🟢", "HOLD_EMPTY": "🔴", "BUY": "🟢", "SWITCH": "🔄"}
    act = signal.action
    ico = action_icon.get(act, "⚪")

    real_str = f"{real['code']}@{real['value']:.0f}({real['pnl_pct']:+.2f}%)" if real else "无M3持仓"
    init_val = shadow.get("initial_value", 0)
    if init_val > 0:
        shadow_pnl = (shadow["nav"] / init_val - 1) * 100
        shadow_str = f"{shadow['holding_code'] or '现金'} NAV={shadow['nav']:.2f}({shadow_pnl:+.2f}%)"
    else:
        shadow_str = f"NAV={shadow['nav']:.2f}"

    log.info(f"[{on_date}] {ico} {act} | 第1:{signal.top1_code}(M3={signal.top1_momentum:.4f}) | 负占比:{signal.neg_ratio:.0%}")
    log.info(f"         实盘→ {real_str}")
    log.info(f"         虚盘→ {shadow_str}")
    log.info(f"         信号理由: {signal.reason}")

    return True


def backfill(conn, start_date, end_date):
    """从start_date到end_date逐日回填"""
    rows = lgdb.fetch_kline_rows("159915", start=start_date, end=end_date)
    dates = sorted({str(r.get("date") or "") for r in rows})

    log.info(f"回填 {len(dates)} 个交易日: {start_date} ~ {end_date}")
    success = 0
    for d in dates:
        if process_date(conn, d):
            success += 1
    log.info(f"完成: {success}/{len(dates)} 天写入成功")





def main():
    args = sys.argv[1:]

    if "--backfill" in args:
        backfill(None, "2026-07-10", datetime.now().strftime("%Y-%m-%d"))
        return

    date_idx = None
    for i, a in enumerate(args):
        if a == "--date" and i + 1 < len(args):
            date_idx = args[i + 1]
            break

    target_date = date_idx or datetime.now().strftime("%Y-%m-%d")
    use_live = "--live" in args

    if use_live:
        live = fetch_live_prices(ETF_CODES)
        if "error" in live:
            log.error(f"[实时行情获取失败] {live['error']}")
            return
        log.info(f"[实时] 获取{live['count']}只ETF行情")
        process_date(None, target_date, use_live_prices=live["prices"])
    else:
        process_date(None, target_date)


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="etf-track-nav.log")
    main()
