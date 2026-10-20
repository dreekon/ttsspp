#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
restore_local_review_data.py — 一次性恢复本地复盘脚本依赖数据（DuckDB 版）

背景: 本地 trading_data.db 被空文件覆盖（0 张表），且无历史备份可回滚。
远程 StockDB (10.10.10.10:8000) 为规范数据源，含 daily_kline（含ETF）/ etf_nav /
daily_sentiment / daily_margin / daily_lhb。

本脚本把复盘脚本（daily_board_report / daily_board_review_v4）读取的表从远程回填：
- etf_klines        ← 远程 daily_kline（fund类型，S8池+ETF池，近120交易日）
- daily_sentiment   ← 远程 daily_sentiment
- daily_margin      ← 远程 daily_margin
- daily_lhb         ← 远程 daily_lhb
- market_klines     ← 无远程指数源（zhishu 依赖 zb_core.pyd 不可用），留空（复盘优雅降级）
- north_bound       ← 远程无北向表，留空（复盘输出"数据待采集"）

只恢复数据，不改变任何策略/数据逻辑。可重复执行（INSERT OR REPLACE 幂等）。
"""
import os
import sys
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from review_schema import ensure_review_schema
from db import get_conn

STOCKDB_URL = "http://10.10.10.10:8000"
MAX_DAYS = 120

# 复盘脚本实际查询的 ETF 代码集（S8池 + 板块MA20映射 + 通用池）
ETF_CODES = sorted(set([
    # S8 动量池 (daily_board_report / v4)
    '159915', '510300', '588000', '513100', '513030', '513520',
    '513310', '501225', '513290', '518880', '159985', '160723',
    '512890', '161716', '511880',
    # daily_board_report 板块MA20反向映射 etf_codes
    '512170', '159992', '515220', '516670', '515250', '518880',
    '512400', '512880', '512480', '512660', '159732', '515230',
    '159869', '512070', '512800', '516970', '159647', '562500',
    '515790',
    # ETF 策略池（config.py ETF_POOL 子集，用于板块MA20）
    '159338', '159928', '512690', '159996', '512480', '159611',
    '512400', '159227', '159869', '513100', '513500', '513260',
    '159792', '512170', '513060', '159622', '512800', '512070',
    '159915', '159845', '588000', '510500',
]))


def stockdb_sql(sql, max_rows=100000):
    r = requests.post(f'{STOCKDB_URL}/api/sql',
                      json={'sql': sql, 'max_rows': max_rows}, timeout=120)
    r.raise_for_status()
    data = r.json()
    if not data.get('ok'):
        raise RuntimeError(f"remote sql error: {data}")
    return data.get('rows') or []


def restore_etf_klines(conn):
    """远程 daily_kline(fund) → 本地 etf_klines（近 MAX_DAYS 交易日，复盘只用最近20日）"""
    codes_in = ",".join(f"'{c}'" for c in ETF_CODES)
    # 取最大日期为基准回看 MAX_DAYS 个自然日，足够覆盖复盘脚本所需的最近20根K线
    sql = (
        "SELECT code, date, open, high, low, close, volume, amount "
        "FROM daily_kline "
        f"WHERE code IN ({codes_in}) AND date >= (SELECT MAX(date) - {MAX_DAYS * 100} FROM daily_kline) "
        "ORDER BY code, date DESC"
    )
    rows = stockdb_sql(sql)
    conn.execute("DELETE FROM etf_klines")
    conn.executemany(
        "INSERT OR REPLACE INTO etf_klines (code, date, open, close, high, low, volume, amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(code, str(date), o, c, h, l, vol, amt) for code, date, o, h, l, c, vol, amt in rows],
    )
    return len(rows)


def restore_table(conn, table, remote_sql):
    """远程表 → 本地同名表（按列顺序直接拷贝）"""
    r = requests.post(f'{STOCKDB_URL}/api/sql',
                      json={'sql': remote_sql, 'max_rows': 100000}, timeout=120)
    r.raise_for_status()
    data = r.json()
    if not data.get('ok'):
        raise RuntimeError(f"remote sql error: {data}")
    rows = data.get('rows') or []
    if not rows:
        return 0
    cols = data.get('columns') or []  # 远程返回列名为字符串列表
    if not cols:
        return 0
    col_str = ",".join(cols)
    ph = ",".join("?" for _ in cols)
    conn.executemany(f"INSERT OR REPLACE INTO {table} ({col_str}) VALUES ({ph})", [list(row) for row in rows])
    return len(rows)


def main():
    with get_conn() as conn:
        ensure_review_schema(conn)
        print("[1/4] 重建表结构 OK")
        n = restore_etf_klines(conn)
        print(f"[2/4] etf_klines 回填: {n} 行")
        n = restore_table(conn, "daily_sentiment",
                          "SELECT date, limit_up_count, limit_down_count, broken_up_count, "
                          "strong_count, up_ratio, activity_score FROM daily_sentiment ORDER BY date")
        print(f"[3/4] daily_sentiment 回填: {n} 行")
        n = restore_table(conn, "daily_margin",
                          "SELECT date, sh_balance, sz_balance, total_balance FROM daily_margin ORDER BY date")
        print(f"[3.5/4] daily_margin 回填: {n} 行")
        n = restore_table(conn, "daily_lhb",
                          "SELECT date, code, name, reason, close, chg_pct, net_buy FROM daily_lhb ORDER BY date")
        print(f"[4/4] daily_lhb 回填: {n} 行")
    print("完成")


if __name__ == "__main__":
    main()
