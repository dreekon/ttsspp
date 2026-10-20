#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「前5%个股成交额占比」指标计算工具（参考温度计，非交易信号）

口径（博主原文）：每月末将所有A股按当月成交额从高到低排序，
取前5%的个股成交额总和 / 当月全部A股总成交额。
- 全A = 沪主板60/深主板00/创业板30/科创板68（排除ETF/基金/北交所）
- 数据源：远程 StockDB daily_kline.amount（元）
- 阈值：45%（博主称历史触发关键变化）——验证结论：方向不唯一，仅作情绪温度计

用法：
  python3 concentration_ratio.py            # 全历史 + 最新值
  python3 concentration_ratio.py --month 202606   # 指定月份
  python3 concentration_ratio.py --save     # 更新 trading/data/concentration_ratio.csv

验证报告：docs/成交额集中度指标验证-20260816.md（2026-08-16，含假信号检验）
"""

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
import argparse, json, sys, urllib.request
from collections import defaultdict

URL = 'http://10.10.10.10:8000/api/sql'
STOCK_PREFIX = ('60%', '00%', '30%', '68%')
THRESHOLD = 45.0


def sql(q, max_rows=600000):
    req = urllib.request.Request(URL, data=json.dumps({'sql': q, 'max_rows': max_rows}).encode(),
                                 headers={'Content-Type': 'application/json'})
    try:
        r = json.loads(urllib.request.urlopen(req, timeout=120).read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read()[:300]}")
    assert r.get('ok'), r
    return r['rows']


def iter_months(start='200001', end='202608'):
    ym = start
    while ym <= end:
        y, m = int(ym[:4]), int(ym[4:])
        m += 1
        if m > 12:
            y, m = y + 1, 1
        yield ym
        ym = f"{y:04d}{m:02d}"


def monthly_ratio(ym):
    """单月: 全A当月成交额排序, 前5%个股成交额占比"""
    rows = sql(f"""
SELECT substr(CAST(date AS VARCHAR),1,6) AS ym, code, SUM(amount) AS amt
FROM daily_kline
WHERE (code LIKE '60%' OR code LIKE '00%' OR code LIKE '30%' OR code LIKE '68%')
  AND amount > 0 AND substr(CAST(date AS VARCHAR),1,6) = '{ym}'
GROUP BY ym, code
""")
    if not rows:
        return None
    lst = sorted(((r[2], r[1]) for r in rows), reverse=True)
    total = sum(a for a, _ in lst)
    n_top = max(1, round(len(lst) * 0.05))
    top_sum = sum(a for a, _ in lst[:n_top])
    return {'ym': ym, 'n_stocks': len(lst), 'ratio_pct': round(top_sum / total * 100, 2)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--month', help='指定月份 YYYYMM')
    ap.add_argument('--save', action='store_true', help='更新 trading/data/concentration_ratio.csv')
    args = ap.parse_args()

    if args.month:
        r = monthly_ratio(args.month)
        if not r:
            print(f"{args.month}: 无数据"); sys.exit(1)
        flag = '⚠️>45%' if r['ratio_pct'] > THRESHOLD else '正常'
        print(f"{r['ym']}: 指标 {r['ratio_pct']:.2f}% ({flag}), 样本 {r['n_stocks']} 只")
        return

    # 全历史
    print(f"{'月份':<8}{'个股数':<8}{'指标%':<8}{'状态'}")
    all_rows = []
    for ym in iter_months():
        r = monthly_ratio(ym)
        if r:
            all_rows.append(r)
            flag = '⚠️>45%' if r['ratio_pct'] > THRESHOLD else ''
            print(f"{r['ym']:<10}{r['n_stocks']:<10}{r['ratio_pct']:<8.2f}{flag}")

    latest = all_rows[-1]
    flag = '⚠️>45%' if latest['ratio_pct'] > THRESHOLD else '正常'
    print(f"\n最新({latest['ym']}): {latest['ratio_pct']:.2f}% ({flag})")

    if args.save:
        import os
        p = os.path.expanduser(TSP_HOME + '/scripts/trading/data/concentration_ratio.csv')
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w') as f:
            f.write('ym,n_stocks,ratio_pct\n')
            for r in all_rows:
                f.write(f"{r['ym']},{r['n_stocks']},{r['ratio_pct']}\n")
        print(f"已保存: {p}")


if __name__ == '__main__':
    main()
