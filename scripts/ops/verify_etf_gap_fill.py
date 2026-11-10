#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补数前的口径对拍 —— 只读，不写任何数据。

验证 `backfill_etf_daily_from_tdx.py` 的换算是否与 axdata 源表一致。
写盘前必须跑，且 `不一致` 必须为 0。

## 验证什么

把 TDX 行按 canonical 口径换算后，与 axdata `daily` 里同一 `(ts_code, trade_date)`
的 `vol` / `amount` 逐行比对：

    volume = round(tdx.volume)                 # LGDB 存整数手
    amount = round(tdx.amount / 1e4) * 1e4     # LGDB 按万元取整

axdata 本身没有该 `(ts_code, trade_date)` 的行不计入"不一致"，单独计为
`axdata 缺` —— 那正是本次要补的缺口。

## 用法

    backend/.venv/bin/python scripts/ops/verify_etf_gap_fill.py \
        --coverage data/integrity_state/etf_coverage/latest.json

退出码：0 = 一致；1 = 有不一致或读取失败。
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]
AXDATA_DAILY = (
    Path("/Users/admin/projects/axdata/data/core/table=daily/parquet/*/*.parquet")
)
BACKFILL = ROOT / "scripts" / "ops" / "backfill_etf_daily_from_tdx.py"


def _load_backfill():
    spec = importlib.util.spec_from_file_location("_bf", BACKFILL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--coverage", type=Path, required=True,
                    help="audit_etf_daily_coverage.py 输出的 JSON")
    ap.add_argument("--axdata-daily", type=Path, default=AXDATA_DAILY,
                    help="axdata daily parquet glob")
    args = ap.parse_args(argv)

    if not args.coverage.is_file():
        print(f"覆盖报告不存在: {args.coverage}", file=sys.stderr)
        return 1
    if not Path(str(args.axdata_daily).split("*")[0]).parent.exists():
        print(f"axdata daily 路径不可达: {args.axdata_daily}", file=sys.stderr)
        return 1

    bf = _load_backfill()
    plan = bf._load_plan(args.coverage)
    if not plan:
        print("覆盖报告里没有 real_gap，无需对拍")
        return 0

    symbols = sorted({s for v in plan.values() for s in v})
    print(f"拉取 TDX 日K: {len(symbols)} 只 …", flush=True)
    tdx = bf._fetch_tdx(symbols)

    rows = []
    for day, syms in plan.items():
        for sym in syms:
            bar = tdx.get(sym, {}).get(day)
            if bar is not None:
                rows.append(bf._to_canonical_row(sym, day, bar))
    if not rows:
        print("TDX 没有返回任何可用行", file=sys.stderr)
        return 1

    con = duckdb.connect()
    con.execute(
        "create view ax as select ts_code, trade_date, vol, amount "
        f"from read_parquet('{args.axdata_daily}')"
    )

    found = 0
    bad: list[tuple] = []
    miss = 0
    for r in rows:
        ymd = r["date"].replace("-", "")
        got = con.execute(
            "select vol, amount from ax where ts_code = ? and trade_date = ?",
            [r["symbol"], ymd],
        ).fetchall()
        if not got:
            miss += 1
            continue
        found += 1
        vol, amt = got[0]
        if abs(float(vol) - float(r["volume"])) > 0.5 or abs(float(amt) - float(r["amount"])) > 1:
            bad.append((r["symbol"], r["date"], vol, r["volume"], amt, r["amount"]))

    print(f"\n总计 {len(rows)} 行")
    print(f"  axdata 有: {found}  (不一致 {len(bad)})")
    print(f"  axdata 缺: {miss}  (预期：正是 LGDB 断供、TDX 要补的)")
    if bad:
        print("\n不一致明细（前 10 条）:")
        print(f"  {'symbol':12s} {'date':12s} {'ax_vol':>12s} {'tdx_vol':>12s} "
              f"{'ax_amt':>16s} {'tdx_amt':>16s}")
        for sym, day, av, tv, aa, ta in bad[:10]:
            print(f"  {sym:12s} {day:12s} {av:12.2f} {tv:12.2f} {aa:16.2f} {ta:16.2f}")
        print(f"\n❌ 对拍失败：{len(bad)} 行不一致，禁止 --apply")
        return 1

    print("\n✅ 对拍通过：换算与 axdata 源表完全一致，可以 --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
