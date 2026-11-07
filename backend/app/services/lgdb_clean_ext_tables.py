#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""清理 ETF / 基金扩展表中被误分类为 fund/etf 的**股票**记录。

问题（2026-10-22 实测）
-----------------------
`kline_etf_daily_ext` 的 symbol 分类依据是 TSP 现有
`kline_daily`（股票）与 `kline_etf_daily`（ETF）的 symbol 全集。但：

  - `kline_etf_daily` 只有 2025-09-11 起的 264 个分区，
  - 于是 2025-09 之前的所有 ETF 都匹配不到 etf 集合，
  - 加上部分早期 ETF 确实被 TSP 混收进过 `kline_daily`，

结果：
  * `kline_etf_daily_ext` 抽样 3.6% 与 kline_daily 重叠

处理原则
--------
**`kline_daily` 是股票日K的权威来源。** 只要一个 symbol 在某日出现在
`kline_daily` 里，它就不该同时出现在 ETF/基金扩展表中（那是重复数据）。

本脚本逐分区：把 ETF/基金扩展表中、与该日 `kline_daily` symbol 集合相交的行
**删除**。分区因此可能变空——空分区直接删除目录，避免产生空 parquet。

注意：这**不会**动 `kline_daily` 或 `kline_daily_ext`，也不会动 `kline_daily` 里
那些"其实是 ETF"的历史行（那是 TSP 自身历史遗留，改它会影响既有策略回测）。

用法
----
    python lgdb_clean_ext_tables.py --dry-run
    python lgdb_clean_ext_tables.py
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

STOCK = "kline_daily"
# 2026-10-23: kline_fund_daily_ext 已废弃, LOF 并入 kline_etf_daily_ext
TARGETS = ["kline_etf_daily_ext"]


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / STOCK).is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    print(f"data_dir = {data_dir}")

    for tbl in TARGETS:
        root = data_dir / tbl
        parts = sorted(root.glob("date=*/part.parquet"))
        if not parts:
            print(f"{tbl}: 无分区，跳过")
            continue
        removed_total = 0
        kept_rows = 0
        emptied = 0
        touched = 0
        if not a.dry_run:
            from app.tickflow.repository import assert_canonical_write_path

            assert_canonical_write_path(root, "lgdb_ext_backfill")
        for i, p in enumerate(parts, 1):
            d = p.parent.name[5:]
            bp = data_dir / STOCK / f"date={d}" / "part.parquet"
            t = pl.read_parquet(p)
            before = t.height
            if bp.exists():
                stocks = set(pl.read_parquet(bp, columns=["symbol"])["symbol"].to_list())
                t = t.filter(~pl.col("symbol").is_in(list(stocks)))
            removed = before - t.height
            if removed:
                removed_total += removed
                touched += 1
            if t.height == 0:
                emptied += 1
                if not a.dry_run:
                    shutil.rmtree(p.parent, ignore_errors=True)
                continue
            kept_rows += t.height
            if removed and not a.dry_run:
                t.write_parquet(p)
            if i % 1000 == 0:
                print(f"  [{i}/{len(parts)}]", flush=True)
        print(
            f"{tbl}: 分区 {len(parts)} -> 保留 {len(parts)-emptied}"
            f"{'（dry-run 不删）' if a.dry_run and emptied else ''}, "
            f"删除股票重复行 {removed_total:,}, 受影响分区 {touched}, "
            f"清空分区 {emptied}, 保留行 {kept_rows:,}"
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
