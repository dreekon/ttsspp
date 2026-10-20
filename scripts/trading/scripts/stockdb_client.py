#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stockdb_client.py — 远程 StockDB 统一数据访问客户端（实盘脚本用）

数据源：http://10.10.10.10:8000（与回测 common.py 同源）
- K线: /api/sql 查 daily_kline（不复权原始价）+ adjustment_factors 前复权（与回测一致）
- 净值: /api/sql 查 etf_nav
- 持仓: /api/sql 查 user_account_ledger / v_user_holdings

用法：
    from stockdb_client import (
        fetch_klines, fetch_latest_nav, fetch_current_holding,
        fetch_holding_snapshot, stockdb_sql
    )
"""
import os, sys, time, requests

STOCKDB_URL = 'http://10.10.10.10:8000'

def stockdb_sql(sql, max_rows=10000, retries=3, timeout=60):
    """POST /api/sql 执行查询（只读白名单）"""
    last_err = None
    for i in range(retries):
        try:
            r = requests.post(f'{STOCKDB_URL}/api/sql',
                              json={'sql': sql, 'max_rows': max_rows}, timeout=timeout)
            if r.status_code == 200:
                data = r.json()
                if data.get('ok'):
                    return data
                last_err = f"ok=False: {data}"
            else:
                last_err = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:
            last_err = str(e)
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"StockDB SQL 失败: {sql[:80]}... {last_err}")


def _num(x, default=None):
    if x is None:
        return default
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def fetch_klines(code, limit=60, start=None, end=None):
    """读取最近N条日K线（不复权原始价），与回测同源。

    返回 dict: {dates, closes, highs, lows, pctChgs, volumes} 或 None
    """
    cond = f"k.code='{code}'"
    if start:
        cond += f" AND date>={int(start.replace('-',''))}"
    if end:
        cond += f" AND date<={int(end.replace('-',''))}"
    sql = (f"SELECT k.date, k.close, k.high, k.low, k.pct_chg, k.volume "
           f"FROM daily_kline k JOIN stocks s ON k.code=s.code AND s.type='fund' "
           f"WHERE {cond} ORDER BY k.date DESC LIMIT {limit}")
    data = stockdb_sql(sql, max_rows=limit + 10)
    rows = data.get('rows') or []
    if len(rows) < 2:
        return None
    rows.reverse()  # 升序
    return {
        'dates': [str(r[0]) for r in rows],
        'closes': [_num(r[1], 0.0) for r in rows],
        'highs': [_num(r[2], 0.0) for r in rows],
        'lows': [_num(r[3], 0.0) for r in rows],
        'pctChgs': [_num(r[4], 0.0) for r in rows],
        'volumes': [_num(r[5], 0.0) for r in rows],
        'latest_close': _num(rows[-1][1], 0.0),
        'latest_high': _num(rows[-1][2], 0.0),
        'latest_date': str(rows[-1][0]),
    }


def fetch_latest_nav(code):
    """读取 etf_nav 最新净值，返回 (date_str, nav) 或 None"""
    sql = f"SELECT date, nav FROM etf_nav WHERE code='{code}' ORDER BY date DESC LIMIT 1"
    data = stockdb_sql(sql, max_rows=5)
    rows = data.get('rows') or []
    if not rows:
        return None
    return (str(rows[0][0]), _num(rows[0][1]))


def fetch_current_holding(codes=None):
    """从 v_user_holdings 获取当前持仓（S10策略的持仓）。

    返回 dict {code: {code, name, qty, date, price}} 或 None
    """
    where = ''
    if codes:
        in_list = ','.join(f"'{c}'" for c in codes)
        where = f" WHERE code IN ({in_list})"
    sql = f"SELECT code, name, position_balance, date, price FROM v_user_holdings{where} ORDER BY code"
    try:
        data = stockdb_sql(sql, max_rows=100)
    except RuntimeError:
        return None
    rows = data.get('rows') or []
    if not rows:
        return None
    holdings = {}
    for r in rows:
        code = r[0]
        qty = int(r[2] or 0)
        if qty > 0:
            holdings[code] = {
                'code': code,
                'name': r[1],
                'qty': qty,
                'date': str(r[3]),
                'price': _num(r[4], 0.0),
            }
    return holdings or None


def fetch_cash_balance():
    """获取最新现金余额（取 ledger 最新一条 cash_balance）"""
    # ⚠️ 表按券商导出倒序文件插入：rowid 小 = 文件最前 = 日期最新。ASC 取最新。
    sql = "SELECT date, cash_balance FROM user_account_ledger ORDER BY rowid ASC LIMIT 1"
    try:
        data = stockdb_sql(sql, max_rows=5)
        rows = data.get('rows') or []
        if rows:
            return {'date': str(rows[0][0]), 'cash': _num(rows[0][1], 0.0)}
    except RuntimeError:
        pass
    return None
