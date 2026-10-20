#!/usr/bin/env python3
"""日K线数据源切换审计脚本 — 核对 10jqka vs baostock 数据一致性"""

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
from datetime import datetime

from db import get_conn

REPORT = []


def p(*args):
    line = " ".join(str(a) for a in args)
    REPORT.append(line)
    print(line)


def safe(v, fmt=".4f"):
    """Return formatted str if v is not None, else 'NULL'"""
    if v is None:
        return "NULL"
    try:
        return format(v, fmt)
    except (TypeError, ValueError):
        return str(v)


def run_query(conn, sql, params=None):
    cur = conn.execute(sql, params or ())
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    return rows, cols


def dicts(conn, sql, params=None):
    """Return list of dicts for easier access"""
    rows, cols = run_query(conn, sql, params)
    return [dict(zip(cols, row)) for row in rows]


# ──────────────────────────────────────────
# 1. 全局概览
# ──────────────────────────────────────────
p("=" * 80)
p(f"日K线数据源切换审计 · {datetime.now().strftime('%Y-%m-%d %H:%M')}")
p("=" * 80)

with get_conn() as conn:
    # 总行数
    total_rows = conn.execute("SELECT COUNT(*) FROM stock_klines").fetchone()[0]
    p(f"\n📊 总行数: {total_rows:,}")

    # 各源统计
    p("\n📦 数据源分布:")
    for r in dicts(conn, "SELECT source, COUNT(*) AS cnt FROM stock_klines GROUP BY source ORDER BY cnt DESC"):
        p(f"   {r['source']:>10s}: {r['cnt']:>10,} 行 ({r['cnt'] / total_rows * 100:.1f}%)")

    # 日期范围
    r = dicts(conn, "SELECT MIN(date) AS mn, MAX(date) AS mx FROM stock_klines")[0]
    p(f"\n📅 日期范围: {r['mn']} ~ {r['mx']}")

    # 各源日期范围
    p("\n📅 各源日期范围:")
    for r in dicts(
        conn, "SELECT source, MIN(date) AS mn, MAX(date) AS mx, COUNT(*) AS cnt FROM stock_klines GROUP BY source"
    ):
        p(f"   {r['source']:>10s}: {r['mn']} ~ {r['mx']}  ({r['cnt']:,} 行)")

    # 今日数据
    today = "2026-07-16"
    p(f"\n📅 {today} 数据:")
    for r in dicts(conn, "SELECT source, COUNT(*) AS cnt FROM stock_klines WHERE date=? GROUP BY source", (today,)):
        p(f"   {r['source']:>10s}: {r['cnt']:>6,} 行")
    today_stocks = conn.execute("SELECT COUNT(DISTINCT code) FROM stock_klines WHERE date=?", (today,)).fetchone()[0]
    p(f"   今日有数据股票: {today_stocks:,}")

    total_unique_stocks = conn.execute("SELECT COUNT(DISTINCT code) FROM stock_klines").fetchone()[0]
    p(f"   总唯一股票: {total_unique_stocks:,}")

    # ──────────────────────────────────────────
    # 2. 源码一致性对比
    # ──────────────────────────────────────────
    p("\n" + "=" * 80)
    p("🔍 2. 数据源一致性对比 (10jqka vs baostock)")
    p("=" * 80)

    # 2a. 重叠数量
    overlap = conn.execute("""
        SELECT COUNT(*) FROM (
            SELECT code, date FROM stock_klines WHERE source='10jqka'
            INTERSECT
            SELECT code, date FROM stock_klines WHERE source='baostock'
        )
    """).fetchone()[0]
    p(f"\n  同一股票同一天两源均有: {overlap:,} 行")

    if overlap == 0:
        p("\n  ⚠️ 10jqka和baostock没有任何重叠的行！调查原因...")

        # 检查是否有code同时存在于两个源
        overlap_codes = conn.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT code FROM stock_klines WHERE source='10jqka'
                INTERSECT
                SELECT DISTINCT code FROM stock_klines WHERE source='baostock'
            )
        """).fetchone()[0]
        p(f"  两源都有的股票数: {overlap_codes}")

        # 检查日期重叠
        overlap_dates = conn.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT date FROM stock_klines WHERE source='10jqka'
                INTERSECT
                SELECT DISTINCT date FROM stock_klines WHERE source='baostock'
            )
        """).fetchone()[0]
        p(f"  两源都有的日期: {overlap_dates}")

        # 检查 baostock 日期分布
        p("\n  Baostock日期分布 (按年):")
        for r in dicts(
            conn,
            "SELECT SUBSTR(date,1,4) AS yr, COUNT(*) AS cnt, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE source='baostock' GROUP BY yr ORDER BY yr",
        ):
            p(f"    {r['yr']}: {r['cnt']:>8,} 行, {r['stocks']:>5} 只股票")

        p("\n  10jqka日期分布 (按年):")
        for r in dicts(
            conn,
            "SELECT SUBSTR(date,1,4) AS yr, COUNT(*) AS cnt, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE source='10jqka' GROUP BY yr ORDER BY yr",
        ):
            p(f"    {r['yr']}: {r['cnt']:>8,} 行, {r['stocks']:>5} 只股票")

        # 检查一下是否有 code 映射问题 — baostock 的代码是否都正确
        p("\n  检查Baostock股票代码样本 (前15):")
        for r in dicts(
            conn, "SELECT DISTINCT code FROM stock_klines WHERE source='baostock' ORDER BY code LIMIT 15"
        ):
            p(f"    {r['code']}")

        p("\n  检查10jqka股票代码样本 (前15):")
        for r in dicts(conn, "SELECT DISTINCT code FROM stock_klines WHERE source='10jqka' ORDER BY code LIMIT 15"):
            p(f"    {r['code']}")
    else:
        # 价格比较
        r = dicts(
            conn,
            """
            SELECT
                COUNT(*) AS N,
                ROUND(AVG(ABS(a.close - b.close)), 6) AS avg_close_diff,
                ROUND(AVG(ABS(a.open  - b.open)),  6) AS avg_open_diff,
                ROUND(AVG(ABS(a.high  - b.high)),  6) AS avg_high_diff,
                ROUND(AVG(ABS(a.low   - b.low)),   6) AS avg_low_diff,
                ROUND(AVG(ABS(a.volume - b.volume)), 0) AS avg_vol_diff,
                ROUND(AVG(ABS(a.amount - b.amount)), 0) AS avg_amt_diff,
                ROUND(MAX(ABS(a.close - b.close)), 6) AS max_close_diff,
                ROUND(MAX(ABS(a.volume - b.volume)), 0) AS max_vol_diff,
                ROUND(AVG(CASE WHEN b.close > 0 THEN ABS(a.close - b.close) / b.close ELSE 0 END) * 100, 4) AS avg_close_diff_pct
            FROM stock_klines a
            JOIN stock_klines b ON a.code=b.code AND a.date=b.date
            WHERE a.source='10jqka' AND b.source='baostock'
        """,
        )[0]

        p("\n  价格量差异:")
        for k, v in r.items():
            if v is not None:
                p(f"    {k}: {v}")

        # 收盘价差异较大的样本
        p("\n  收盘价差异 > 1% 的样本 (最多30):")
        for r in dicts(
            conn,
            """
            SELECT a.code, a.date,
                   a.close AS close_10jqka, b.close AS close_bs,
                   ROUND((a.close - b.close) / NULLIF(b.close, 0) * 100, 2) AS diff_pct
            FROM stock_klines a
            JOIN stock_klines b ON a.code=b.code AND a.date=b.date
            WHERE a.source='10jqka' AND b.source='baostock'
              AND b.close > 0
              AND ABS(a.close - b.close) / b.close > 0.01
            ORDER BY diff_pct DESC
            LIMIT 30
        """,
        ):
            p(
                f"    {r['code']:>8s} {r['date']}  10jqka={safe(r['close_10jqka'])}  bs={safe(r['close_bs'])}  {r['diff_pct']:>7.2f}%"
            )

    # ──────────────────────────────────────────
    # 3. 数据完整性
    # ──────────────────────────────────────────
    p("\n" + "=" * 80)
    p("🔍 3. 数据完整性检查")
    p("=" * 80)

    # 检查空白/空值
    p("\n  空值/零值检查:")
    for field in ["open", "high", "low", "close", "volume", "amount"]:
        cnt = conn.execute(f"SELECT COUNT(*) FROM stock_klines WHERE {field} IS NULL").fetchone()[0]
        if cnt > 0:
            p(f"    {field} IS NULL: {cnt:,} 行 ⚠️")
        zero = conn.execute(f"SELECT COUNT(*) FROM stock_klines WHERE {field} = 0").fetchone()[0]
        if zero > 0:
            p(f"    {field}=0: {zero:,} 行")

    # 极端价格
    p("\n  极端价格 (close>10000 或 close<0.01, 前20):")
    for r in dicts(
        conn,
        """
        SELECT code, date, close, source FROM stock_klines
        WHERE close > 10000 OR close < 0.01
        ORDER BY close DESC
        LIMIT 20
    """,
    ):
        p(f"    {r['code']:>8s} {r['date']} close={safe(r['close'])} ({r['source']})")
    else:
        p("    无")

    # ──────────────────────────────────────────
    # 4. 今日实时数据验证
    # ──────────────────────────────────────────
    p("\n" + "=" * 80)
    p(f"🔍 4. 今日数据验证 ({today})")
    p("=" * 80)

    # 今日异常值
    p("\n  今日异常值 (close<=0 或 open<=0):")
    cnt = conn.execute(
        """
        SELECT COUNT(*) FROM stock_klines
        WHERE date=? AND (close <= 0 OR open <= 0)
    """,
        (today,),
    ).fetchone()[0]
    p(f"    {cnt} 行")
    if cnt > 0:
        for r in dicts(
            conn,
            """
            SELECT code, open, high, low, close, volume, source
            FROM stock_klines WHERE date=? AND (close <= 0 OR open <= 0)
            ORDER BY code LIMIT 20
        """,
            (today,),
        ):
            p(
                f"    {r['code']:>8s} o={r['open']} h={r['high']} l={r['low']} c={r['close']} v={r['volume']} ({r['source']})"
            )

    # 今日停牌 (volume=0)
    cnt = conn.execute("SELECT COUNT(*) FROM stock_klines WHERE date=? AND volume = 0", (today,)).fetchone()[0]
    p(f"\n  今日停牌 (volume=0): {cnt} 只")
    if cnt > 0 and cnt <= 30:
        for r in dicts(
            conn, "SELECT code, close, source FROM stock_klines WHERE date=? AND volume=0 ORDER BY code", (today,)
        ):
            p(f"    {r['code']:>8s} close={safe(r['close'])} ({r['source']})")
    elif cnt > 30:
        p(f"    (过多不显示全部, 共{cnt}只)")

    # ──────────────────────────────────────────
    # 5. 代码映射检查
    # ──────────────────────────────────────────
    p("\n" + "=" * 80)
    p("🔍 5. 代码映射检查")
    p("=" * 80)

    # Baostock 股票前缀分布
    p("\n  Baostock 股票前缀分布:")
    for r in dicts(
        conn,
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE source='baostock' GROUP BY prefix ORDER BY prefix",
    ):
        p(f"    {r['prefix']}: {r['stocks']:>5} 只")

    p("\n  10jqka 股票前缀分布:")
    for r in dicts(
        conn,
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE source='10jqka' GROUP BY prefix ORDER BY prefix",
    ):
        p(f"    {r['prefix']}: {r['stocks']:>5} 只")

    # baostock 映射检查：5/6/9→sh 应该是完整的（A股主板5,6开头，科创板688, 创业板3开头--sz）
    # 但如果 baostock 把一些 sh 的股票错误映射到了 sz... 比如 00开头和3开头应该是sz。
    # 我们可以检查 baostock 返回的数据是不是有"sh."相关的特征
    # 不需要查sh/sz，直接看是否有正确获取数据
    p("\n  Baostock 映射规则: 5/6/9→sh., 其余→sz.")
    bs_prefixes = dicts(
        conn,
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(DISTINCT code) AS stocks, MIN(date) AS min_d, MAX(date) AS max_d FROM stock_klines WHERE source='baostock' GROUP BY prefix ORDER BY prefix",
    )
    for r in bs_prefixes:
        prefix = r["prefix"]
        expected_market = "sh." if prefix in ("5", "6", "9") else "sz."
        p(f"    {prefix}*** → {expected_market}: {r['stocks']:>5} 只, 日期{r['min_d']}~{r['max_d']}")

    # 今日数据中两源都有的股票 (检查今日实时数据一致性)
    today_overlap = dicts(
        conn,
        """
        SELECT COUNT(*) AS cnt FROM (
            SELECT DISTINCT code FROM stock_klines WHERE date=? AND source='10jqka'
            INTERSECT
            SELECT DISTINCT code FROM stock_klines WHERE date=? AND source='baostock'
        )
    """,
        (today, today),
    )
    p(f"\n  今日两源都有的股票: {today_overlap[0]['cnt']} 只")

    if today_overlap[0]["cnt"] > 0:
        p("\n  今日双源股票价格对比 (前20):")
        for r in dicts(
            conn,
            """
            SELECT a.code,
                   a.close AS c10, b.close AS cbs,
                   a.volume AS v10, b.volume AS vbs,
                   ROUND((a.close - b.close) / NULLIF(b.close, 0) * 100, 2) AS diff_pct
            FROM stock_klines a
            JOIN stock_klines b ON a.code=b.code
            WHERE a.date=? AND b.date=?
              AND a.source='10jqka' AND b.source='baostock'
            ORDER BY a.code LIMIT 20
        """,
            (today, today),
        ):
            p(
                f"    {r['code']:>8s}  c10={safe(r['c10'])}  cbs={safe(r['cbs'])}  diff={r['diff_pct']:>7.2f}%  v10={r['v10']:>12,.0f}  vbs={r['vbs']:>12,.0f}"
            )

    # adjust_type 检查
    r = dicts(
        conn,
        "SELECT adjust_type, source, COUNT(*) AS cnt FROM stock_klines GROUP BY adjust_type, source ORDER BY adjust_type, source",
    )
    p("\n  adjust_type 分布:")
    for x in r:
        p(f"    adjust_type={x['adjust_type']:>5s}  source={x['source']:>10s}: {x['cnt']:,} 行")

    # isST 检查
    st = conn.execute("SELECT COUNT(*) FROM stock_klines WHERE isST = 1 AND source='baostock'").fetchone()[0]
    p(f"\n  Baostock标记ST: {st:,} 行")

    # ──────────────────────────────────────────
    # 最终摘要
    # ──────────────────────────────────────────
    p("\n" + "=" * 80)
    p("📋 审计摘要")
    p("=" * 80)
    p(f"\n  总行数: {total_rows:,}")
    p(f"  总股票: {total_unique_stocks:,}")
    p(
        f"  今日数据: {today_stocks:,} 股票, {dicts(conn, 'SELECT COUNT(*) AS cnt FROM stock_klines WHERE date=?', (today,))[0]['cnt']} 行"
    )
    p(f"  两源重叠: {overlap:,} 行 (同一股票同一天)")
    if overlap > 0:
        avg_diff = conn.execute("""
            SELECT ROUND(AVG(ABS(a.close - b.close) / NULLIF(b.close, 0)) * 100, 4)
            FROM stock_klines a
            JOIN stock_klines b ON a.code=b.code AND a.date=b.date
            WHERE a.source='10jqka' AND b.source='baostock' AND b.close > 0
        """).fetchone()[0]
        if avg_diff is not None:
            p(f"  平均收盘价差异: {avg_diff:.4f}%")
    else:
        p("  ⚠️ 数据源不一致: 10jqka和baostock无重叠行 — baostock为2018-2020历史补数据，10jqka为全局数据")

    # Save report
    report_path = os.path.expanduser(f"~/doc/audit/kline_audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(REPORT))
    p(f"\n  审计报告已保存: {report_path}")
