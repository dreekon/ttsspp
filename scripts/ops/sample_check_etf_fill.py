#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补数后抽样对拍：TSP canonical vs axdata 源表 —— 只读。

`verify_etf_gap_fill.py` 依赖覆盖报告里的 `real_gap`；补完之后 real_gap 为空，
那个脚本就没东西可对拍了。本脚本改为**按指定 symbol × date 直接对拍**，
用于补数后的验收。

## 对拍内容

    open / high / low / close  完全一致（容差 0.002）
    volume                     完全一致（整数手）
    amount                     完全一致（万元整）

## 用法

    backend/.venv/bin/python scripts/ops/sample_check_etf_fill.py \
        --symbols 508001.SH 180102.SZ --dates 2026-10-08 2026-10-27
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.table_reader import partition_parquets  # noqa: E402

AXDATA_DAILY = "/Users/admin/projects/axdata/data/core/table=daily/parquet/*/*.parquet"
PRICE_TOL = 0.002


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", nargs="+", required=True)
    ap.add_argument("--dates", nargs="+", required=True, help="YYYY-MM-DD")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--axdata-daily", default=AXDATA_DAILY)
    args = ap.parse_args(argv)

    con = duckdb.connect()
    con.execute(
        "create view ax as select ts_code, trade_date, open, high, low, close, vol, amount "
        f"from read_parquet('{args.axdata_daily}')"
    )

    bad = 0
    checked = 0
    for day in sorted(args.dates):
        files = partition_parquets(args.data_dir / "kline_etf_daily" / f"date={day}")
        if not files:
            print(f"{day}: 分区不存在", file=sys.stderr)
            bad += 1
            continue
        tsp = pl.read_parquet(files, missing_columns="insert").filter(pl.col("symbol").is_in(args.symbols))
        for sym in args.symbols:
            row = tsp.filter(pl.col("symbol") == sym)
            ymd = day.replace("-", "")
            ax = con.execute(
                "select open, high, low, close, vol, amount from ax "
                "where ts_code = ? and trade_date = ?",
                [sym, ymd],
            ).fetchall()
            if row.height == 0:
                print(f"  {sym} {day}: TSP 无行")
                bad += 1
                continue
            if not ax:
                print(f"  {sym} {day}: axdata 无行（跳过，不判失败）")
                continue
            checked += 1
            r = row.row(0, named=True)
            ao, ah, al, ac, av, aa = ax[0]
            diffs = []
            for name, mine, theirs in (
                ("open", r["open"], ao), ("high", r["high"], ah),
                ("low", r["low"], al), ("close", r["close"], ac),
            ):
                if abs(float(mine) - float(theirs)) > PRICE_TOL:
                    diffs.append(f"{name} {mine}≠{theirs}")
            if abs(float(r["volume"]) - float(av)) > 0.5:
                diffs.append(f"volume {r['volume']}≠{av}")
            if abs(float(r["amount"]) - float(aa)) > 1:
                diffs.append(f"amount {r['amount']}≠{aa}")
            if diffs:
                print(f"  ❌ {sym} {day}: {', '.join(diffs)}")
                bad += 1
            else:
                print(f"  ✅ {sym} {day}: OHLCV+amount 一致")

    print(f"\n对拍 {checked} 组，失败 {bad} 组")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
