#!/usr/bin/env python3
"""深入调查数据源映射问题 — 第二层审计"""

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
    # ─────────── 1. Baostock 6前缀股票 ───────────
    p("=" * 80)
    p("🔍 F1: Baostock 唯一的 6xxxx 股票是谁？")
    p("=" * 80)
    for r in conn.execute(
        "SELECT DISTINCT code, COUNT(*) AS cnt, MIN(date) AS min_d, MAX(date) AS max_d FROM stock_klines WHERE source='baostock' AND code LIKE '6%' GROUP BY code"
    ).fetchall():
        p(f"  代码={r[0]}, 行数={r[1]}, 日期={r[2]}~{r[3]}")
    p("  说明: 正常应有很多6xxxx上海主板A股, 目前只有1只, 表明映射可能有问题")

    # ─────────── 2. Baostock 5前缀股票 ───────────
    p("\n" + "=" * 80)
    p("🔍 F2: Baostock 5xxxx 股票 (900只) 是什么？")
    p("=" * 80)
    cnt_5 = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='baostock' AND code LIKE '5%'"
    ).fetchone()[0]
    p(f"  5xxxx股票总数: {cnt_5}")
    for r in conn.execute(
        "SELECT code, MIN(date) AS min_d, MAX(date) AS max_d, COUNT(*) AS cnt FROM stock_klines WHERE source='baostock' AND code LIKE '5%' GROUP BY code ORDER BY code LIMIT 20"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}~{r[2]}  {r[3]}行")
    p("  ...")
    for r in conn.execute(
        "SELECT code, MIN(date) AS min_d, MAX(date) AS max_d, COUNT(*) AS cnt FROM stock_klines WHERE source='baostock' AND code LIKE '5%' GROUP BY code ORDER BY code DESC LIMIT 10"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}~{r[2]}  {r[3]}行")

    # 检查5开头股票在10jqka中是否存在
    cnt_5_in_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '5%'"
    ).fetchone()[0]
    p(f"\n  5xxxx在10jqka中的数量: {cnt_5_in_10jqka}")

    # ─────────── 3. Baostock 1前缀股票 ───────────
    p("\n" + "=" * 80)
    p("🔍 F3: Baostock 1xxxx 股票 (695只) 是什么？")
    p("=" * 80)
    for r in conn.execute(
        "SELECT code, MIN(date) AS min_d, MAX(date) AS max_d, COUNT(*) AS cnt FROM stock_klines WHERE source='baostock' AND code LIKE '1%' GROUP BY code ORDER BY code LIMIT 15"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}~{r[2]}  {r[3]}行")
    p("  ...")
    for r in conn.execute(
        "SELECT code, MIN(date) AS min_d, MAX(date) AS max_d FROM stock_klines WHERE source='baostock' AND code LIKE '1%' GROUP BY code ORDER BY code DESC LIMIT 5"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}~{r[2]}")

    # 检查1xxxx的日期分布
    p("\n  1xxxx股票日期范围:")
    for r in conn.execute(
        "SELECT MIN(date), MAX(date) FROM stock_klines WHERE source='baostock' AND code LIKE '1%'"
    ).fetchall():
        p(f"    {r[0]} ~ {r[1]}")

    cnt_1_in_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '1%'"
    ).fetchone()[0]
    p(f"  1xxxx在10jqka中的数量: {cnt_1_in_10jqka}")

    # ─────────── 4. Baostock 3前缀股票 ───────────
    p("\n" + "=" * 80)
    p("🔍 F4: Baostock 3xxxx 股票 (仅5只) — 创业板应该有很多")
    p("=" * 80)
    for r in conn.execute(
        "SELECT DISTINCT code, COUNT(*) AS cnt, MIN(date) AS min_d, MAX(date) AS max_d FROM stock_klines WHERE source='baostock' AND code LIKE '3%' GROUP BY code"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}行  {r[2]}~{r[3]}")
    cnt_3_in_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '3%'"
    ).fetchone()[0]
    p(f"  3xxxx在10jqka中的数量: {cnt_3_in_10jqka}")

    # ─────────── 5. 检查 399002 极端价格 ───────────
    p("\n" + "=" * 80)
    p("🔍 F5: 399002 极端价格 (>20000) — 是股票还是指数？")
    p("=" * 80)
    for r in conn.execute(
        "SELECT MIN(date), MAX(date), AVG(close), COUNT(*) FROM stock_klines WHERE code='399002' AND source='baostock'"
    ).fetchall():
        p(f"  日期: {r[0]}~{r[1]}, 均价: {r[2]:.2f}, 行数: {r[3]}")
    for r in conn.execute(
        "SELECT date, close, volume, amount FROM stock_klines WHERE code='399002' AND source='baostock' ORDER BY date DESC LIMIT 5"
    ).fetchall():
        p(f"    {r[0]} close={r[1]:.2f} volume={r[2]} amount={r[3]}")

    # 检查10jqka是否有399002
    cnt_399002_10jqka = conn.execute(
        "SELECT COUNT(*) FROM stock_klines WHERE code='399002' AND source='10jqka'"
    ).fetchone()[0]
    p(f"  399002在10jqka: {cnt_399002_10jqka}行")

    # ─────────── 6. 今日数据: 10jqka/baostock 覆盖差异 ───────────
    p("\n" + "=" * 80)
    p("🔍 F6: 今日(2026-07-16) 10jqka vs baostock 覆盖对比")
    p("=" * 80)

    # 10jqka今日的前缀分布
    p("\n  10jqka今日前缀分布:")
    for r in conn.execute(
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(*) AS rows, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE date='2026-07-16' AND source='10jqka' GROUP BY prefix ORDER BY prefix"
    ).fetchall():
        p(f"    {r[0]}: {r[1]:>6}行, {r[2]:>5}只股票")

    # baostock今日前缀分布
    p("\n  Baostock今日前缀分布:")
    for r in conn.execute(
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(*) AS rows, COUNT(DISTINCT code) AS stocks FROM stock_klines WHERE date='2026-07-16' AND source='baostock' GROUP BY prefix ORDER BY prefix"
    ).fetchall():
        p(f"    {r[0]}: {r[1]:>6}行, {r[2]:>5}只股票")

    # ─────────── 7. 检查 600000 (经典沪市股) ───────────
    p("\n" + "=" * 80)
    p("🔍 F7: 检查经典股票 600000 (浦发银行) 在两个源中的情况")
    p("=" * 80)
    for r in conn.execute(
        "SELECT source, MIN(date), MAX(date), COUNT(*) FROM stock_klines WHERE code='600000' GROUP BY source"
    ).fetchall():
        p(f"  {r[0]}: {r[1]}~{r[2]}, {r[3]}行")
    # 检查最新几条
    for r in conn.execute(
        "SELECT source, date, close, volume, amount FROM stock_klines WHERE code='600000' ORDER BY date DESC LIMIT 5"
    ).fetchall():
        p(f"  {r[0]:>10s}  {r[1]}  close={r[2]:.2f}  vol={r[3]:,.0f}  amt={r[4]:,.0f}")

    # ─────────── 8. 检查 000001 (经典深市股) ───────────
    p("\n" + "=" * 80)
    p("🔍 F8: 检查 000001 (平安银行) 在两个源中的情况")
    p("=" * 80)
    for r in conn.execute(
        "SELECT source, MIN(date), MAX(date), COUNT(*) FROM stock_klines WHERE code='000001' GROUP BY source"
    ).fetchall():
        p(f"  {r[0]}: {r[1]}~{r[2]}, {r[3]}行")
    for r in conn.execute(
        "SELECT source, date, close, volume, amount FROM stock_klines WHERE code='000001' ORDER BY date DESC LIMIT 5"
    ).fetchall():
        p(f"  {r[0]:>10s}  {r[1]}  close={r[2]:.2f}  vol={r[3]:,.0f}  amt={r[4]:,.0f}")

    # ─────────── 9. Check sina 数据 ───────────
    p("\n" + "=" * 80)
    p("🔍 F9: Sina 数据")
    p("=" * 80)
    for r in conn.execute(
        "SELECT MIN(date), MAX(date), COUNT(DISTINCT code), COUNT(*) FROM stock_klines WHERE source='sina'"
    ).fetchall():
        p(f"  日期: {r[0]}~{r[1]}, 股票: {r[2]}, 行数: {r[3]}")
    for r in conn.execute(
        "SELECT code, date, close FROM stock_klines WHERE source='sina' ORDER BY date DESC LIMIT 10"
    ).fetchall():
        p(f"    {r[0]}  {r[1]}  close={r[2]}")

    # ─────────── 10. 6-prefix missing: 检查是否映射成其他前缀了 ───────────
    p("\n" + "=" * 80)
    p("🔍 F10: 检查616xxx/618xxx/688xxx 科创板股票")
    p("=" * 80)
    # 688xxx stocks
    cnt_688_bs = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='baostock' AND code LIKE '688%'"
    ).fetchone()[0]
    cnt_688_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '688%'"
    ).fetchone()[0]
    p(f"  688xxx 在Baostock: {cnt_688_bs}, 在10jqka: {cnt_688_10jqka}")
    if cnt_688_bs > 0:
        for r in conn.execute(
            "SELECT code FROM stock_klines WHERE source='baostock' AND code LIKE '688%' GROUP BY code LIMIT 5"
        ).fetchall():
            p(f"    {r[0]}")
    # 60xxxx (Shanghai main board)
    cnt_60_bs = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='baostock' AND code LIKE '60%'"
    ).fetchone()[0]
    cnt_60_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '60%'"
    ).fetchone()[0]
    p(f"  60xxxx 在Baostock: {cnt_60_bs}, 在10jqka: {cnt_60_10jqka}")

    # ─────────── 11. 检查是否有股票被映射错了前缀 ───────────
    p("\n" + "=" * 80)
    p("🔍 F11: 检查 00xxxx 在 baostock 是否缺少（应该有很多深市主板）")
    p("=" * 80)
    cnt_00_bs = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='baostock' AND code LIKE '00%'"
    ).fetchone()[0]
    cnt_00_10jqka = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM stock_klines WHERE source='10jqka' AND code LIKE '00%'"
    ).fetchone()[0]
    p(f"  00xxxx 在Baostock: {cnt_00_bs}, 在10jqka: {cnt_00_10jqka}")

    # ─────────── 12. 检查baostock 2026年数据覆盖的股票 ───────────
    p("\n" + "=" * 80)
    p("🔍 F12: Baostock 2026年数据详情")
    p("=" * 80)
    # 按前缀分析2026年baostock数据
    p("\n  Baostock 2026年股票前缀分布:")
    for r in conn.execute(
        "SELECT SUBSTR(code,1,1) AS prefix, COUNT(DISTINCT code) AS stocks, COUNT(*) AS rows FROM stock_klines WHERE source='baostock' AND date LIKE '2026%' GROUP BY prefix ORDER BY prefix"
    ).fetchall():
        p(f"    {r[0]}: {r[1]:>5}只股票, {r[2]:>8}行")

    # 这些2026的baostock数据是从哪里来的？
    p("\n  检查baostock 2026年数据中每日行数(前10天):")
    for r in conn.execute("""
        SELECT date, COUNT(*) AS cnt, COUNT(DISTINCT code) AS stocks
        FROM stock_klines WHERE source='baostock' AND date LIKE '2026%'
        GROUP BY date ORDER BY date DESC LIMIT 10
    """).fetchall():
        p(f"    {r[0]}: {r[1]:>6}行, {r[2]:>5}股票")
