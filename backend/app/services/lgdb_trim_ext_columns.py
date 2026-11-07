#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从三张 ext 附表裁掉与 enriched 冗余的列，收敛为「纯增量信息」附表。

依据（2026-10-22 实测, 见会话记录）
--------------------------------
  volume_hand  vs enriched.volume       : 63.97% 全等, 其余差 1 手(round vs 截断)
  turnover     vs enriched.turnover_rate: 98.71% 相符, 差异行是 LGDB 股本快照陈旧
  source       : 常量 'lgdb', 无业务含义
三者信息含量均 <= enriched 已有列, 删除不损失任何可查询信息。

裁剪后列集（16 -> 13）:
    symbol, date,
    pre_close, pct_chg, amplitude,       # 日内派生(跨日窗口)
    is_st, vol_ratio,
    total_share, float_share,            # 股本快照
    total_mv, float_mv,                  # 市值快照(未复权口径!)
    pe_ttm, pb                           # 估值

注意: total_mv/float_mv 是**未复权真实市值**, 与 enriched.close(前复权)不同口径,
不可相除反推股本; 需反推时用 raw_close(enriched) 或把市值当独立事实用。

用法
----
    python lgdb_trim_ext_columns.py --dry-run
    python lgdb_trim_ext_columns.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

KEEP = [
    "symbol", "date",
    "pre_close", "pct_chg", "amplitude",
    "is_st", "vol_ratio",
    "total_share", "float_share",
    "total_mv", "float_mv",
    "pe_ttm", "pb",
]
DROP = ["volume_hand", "turnover", "source"]

# 2026-10-23: kline_fund_daily_ext 已废弃, LOF 并入 kline_etf_daily_ext
TABLES = ["kline_daily_ext", "kline_etf_daily_ext"]


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / "kline_daily_ext").is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    for tbl in TABLES:
        root = data_dir / tbl
        parts = sorted(root.glob("date=*/part.parquet"))
        if not parts:
            print(f"{tbl}: 无分区，跳过")
            continue
        sample = pl.read_parquet(parts[0], n_rows=0)
        missing = [c for c in KEEP if c not in sample.columns]
        if missing:
            print(f"{tbl}: 缺列 {missing}，跳过（防误删）")
            continue
        n = 0
        for p in parts:
            t = pl.read_parquet(p).select(KEEP)
            if not a.dry_run:
                from app.tickflow.repository import assert_canonical_write_path

                assert_canonical_write_path(p, "lgdb_ext_backfill")
                t.write_parquet(p)
            n += t.height
        print(f"{tbl}: {len(parts)} 分区, {n:,} 行, {len(sample.columns)} -> {len(KEEP)} 列"
              f"{' [dry-run]' if a.dry_run else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
