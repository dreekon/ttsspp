#!/usr/bin/env python3
"""第三层审计 — 价格一致性、今日数据覆盖率"""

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

import os
import sys

sys.path.insert(0, os.path.expanduser(TSP_HOME + "/scripts/trading/scripts"))

from db import get_conn


def p(*args):
    print(" ".join(str(a) for a in args))


with get_conn() as conn:
    # ─────────── 1. 600000 价格连续性检查 ───────────
    p("=" * 80)
    p("🔍 1. 600000 (浦发银行) 价格连续性 — 当前仅10jqka有数据")
    p("=" * 80)
    for r in conn.execute("""
        SELECT date, close, volume, amount, turnover_rate, source
        FROM stock_klines WHERE code='600000'
        ORDER BY date DESC LIMIT 10
    """).fetchall():
        vol_str = f"{r[2]:>10,.0f}" if r[2] is not None else "NULL"
        amt_str = f"{r[3]:>14,.0f}" if r[3] is not None else "NULL"
        p(f"    {r[0]} close={r[1]:>8.2f}  vol={vol_str}  amt={amt_str}  turn={r[4]}  ({r[5]})")

    # ─────────── 2. 000001 价格连续性 ───────────
    p("\n" + "=" * 80)
    p("🔍 2. 000001 (平安银行) 价格连续性 — baostock有2018-2020, 10jqka有2021+")
    p("=" * 80)
    for r in conn.execute("""
        SELECT source, MIN(date), MAX(date), COUNT(*), MIN(close), MAX(close)
        FROM stock_klines WHERE code='000001'
        GROUP BY source
    """).fetchall():
        p(f"    {r[0]:>10s}: {r[1]}~{r[2]}, {r[3]}行, close={r[4]:.2f}~{r[5]:.2f}")

    # 检查最近(2021年附近)两个源价格是否连续
    p("\n  2020-12 和 2021-01 的收盘价:")
    for r in conn.execute("""
        SELECT source, date, close FROM stock_klines
        WHERE code='000001' AND date IN ('2020-12-31', '2021-01-04')
        ORDER BY date, source
    """).fetchall():
        p(f"    {r[0]:>10s}  {r[1]}  close={r[2]}")

    # 仍然检查是否有 baostock 2021年的数据
    for r in conn.execute("""
        SELECT date, close FROM stock_klines
        WHERE code='000001' AND source='baostock' AND date >= '2020-12-01' AND date <= '2021-02-01'
        ORDER BY date
    """).fetchall():
        p(f"    baostock {r[0]} close={r[1]}")

    # ─────────── 3. 检查10jqka今日数据覆盖率 ───────────
    p("\n" + "=" * 80)
    p("🔍 3. 10jqka今日(2026-07-16)覆盖率 vs 历史均值")
    p("=" * 80)

    # 昨日数据
    for r in conn.execute("""
        SELECT source, COUNT(DISTINCT code), COUNT(*)
        FROM stock_klines WHERE date='2026-07-15'
        GROUP BY source
    """).fetchall():
        p(f"  2026-07-15 {r[0]:>10s}: {r[1]:>5}股票, {r[2]:>6}行")

    # 本周数据覆盖
    p("\n  本周每日10jqka覆盖:")
    for r in conn.execute("""
        SELECT date, COUNT(DISTINCT code), COUNT(*)
        FROM stock_klines WHERE source='10jqka' AND date >= '2026-07-13'
        GROUP BY date ORDER BY date
    """).fetchall():
        p(f"    {r[0]}: {r[1]:>5}股票, {r[2]:>6}行")

    # 个股数量分布
    p("\n  10jqka各前缀股票总数:")
    for r in conn.execute("""
        SELECT SUBSTR(code,1,1)||'xxxxx' AS prefix, COUNT(DISTINCT code)
        FROM stock_klines WHERE source='10jqka'
        GROUP BY prefix ORDER BY prefix
    """).fetchall():
        p(f"    {r[0]:>10s}: {r[1]:>5}只")

    # ─────────── 4. 今日10jqka缺失的6xxxx股票 ───────────
    p("\n" + "=" * 80)
    p("🔍 4. 今日10jqka缺失的股票 (有历史数据但今天没有)")
    p("=" * 80)

    # 每日覆盖趋势
    p("\n  10jqka 2026年每月覆盖股票数 (中位数):")
    for r in conn.execute("""
        SELECT SUBSTR(date,1,7) AS ym,
               ROUND(AVG(stocks)) AS avg_stocks,
               MIN(stocks) AS min_stocks,
               MAX(stocks) AS max_stocks
        FROM (
            SELECT date, COUNT(DISTINCT code) AS stocks
            FROM stock_klines WHERE source='10jqka' AND date >= '2026-01-01'
            GROUP BY date
        )
        GROUP BY ym ORDER BY ym
    """).fetchall():
        p(f"    {r[0]}: avg={r[1]:>5}, min={r[2]:>5}, max={r[3]:>5}")

    # 今天 vs 昨天 vs 上周五
    p("\n  今日覆盖对比:")
    today_stocks_10j = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE date='2026-07-16' AND source='10jqka'"
    ).fetchone()[0]
    yesterday_stocks_10j = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE date='2026-07-15' AND source='10jqka'"
    ).fetchone()[0]
    p(f"    今天(7/16) 10jqka: {today_stocks_10j:,} 股票")
    p(f"    昨天(7/15) 10jqka: {yesterday_stocks_10j:,} 股票")

    # 对比今天和昨天都有的6xxxx股票
    only_today = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-16' AND source='10jqka'
            EXCEPT
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-15' AND source='10jqka'
        )
    """).fetchone()[0]
    only_yesterday = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-15' AND source='10jqka'
            EXCEPT
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-16' AND source='10jqka'
        )
    """).fetchone()[0]
    both = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-16' AND source='10jqka'
            INTERSECT
            SELECT DISTINCT code FROM stock_klines WHERE date='2026-07-15' AND source='10jqka'
        )
    """).fetchone()[0]
    p(f"    今天有昨天无: {only_today}")
    p(f"    昨天有今天无: {only_yesterday}")
    p(f"    两日都有: {both}")

    # ─────────── 5. 价格错位检查 ───────────
    p("\n" + "=" * 80)
    p("🔍 5. 价格异常 — 大幅波动检查 (>20% 单日)")
    p("=" * 80)
    for r in conn.execute("""
        SELECT code, date, close, source
        FROM stock_klines WHERE source='10jqka' AND date='2026-07-16'
        AND close < 0.1
        ORDER BY close LIMIT 20
    """).fetchall():
        p(f"    {r[0]} {r[1]} close={r[2]} ({r[3]})")

    # 检查 pctChg 异常
    p("\n  pctChg 异常值 (今日, >20%):")
    for r in conn.execute("""
        SELECT code, date, close, pctChg, source
        FROM stock_klines WHERE date='2026-07-16'
        AND pctChg IS NOT NULL AND ABS(pctChg) > 20
        ORDER BY ABS(pctChg) DESC LIMIT 20
    """).fetchall():
        p(f"    {r[0]} {r[1]} close={r[2]} pctChg={r[3]}% ({r[4]})")

    # ─────────── 6. 689009 (baostock唯一的6xxxx) 价格 ───────────
    p("\n" + "=" * 80)
    p("🔍 6. 689009 (九号公司) — Baostock唯一的6-prefix股票")
    p("=" * 80)
    for r in conn.execute("""
        SELECT source, MIN(date), MAX(date), COUNT(*), MIN(close), MAX(close), AVG(close)
        FROM stock_klines WHERE code='689009'
        GROUP BY source
    """).fetchall():
        p(f"    {r[0]}: {r[1]}~{r[2]}, {r[3]}行, close={r[4]:.2f}~{r[5]:.2f}, avg={r[6]:.2f}")

    # 最新价格对比
    p("\n  最新5行:")
    for r in conn.execute("""
        SELECT source, date, close, volume, amount
        FROM stock_klines WHERE code='689009'
        ORDER BY date DESC LIMIT 5
    """).fetchall():
        p(f"    {r[0]:>10s} {r[1]} close={r[2]} vol={r[3]} amt={r[4]}")

    # ─────────── 7. 早盘/开盘数据检查 ───────────
    p("\n" + "=" * 80)
    p("🔍 7. 今日数据源时间分布 — 是否有长时间不更新的股票")
    p("=" * 80)
    # 检查那些有10jqka历史数据但今天没有的
    p("\n  最近一次更新的日期分布 (10jqka):")
    for r in conn.execute("""
        SELECT last_date, COUNT(*) AS stock_cnt FROM (
            SELECT code, MAX(date) AS last_date
            FROM stock_klines WHERE source='10jqka'
            GROUP BY code
        )
        GROUP BY last_date ORDER BY last_date DESC LIMIT 10
    """).fetchall():
        p(f"    {r[0]}: {r[1]:>5}只股票")
