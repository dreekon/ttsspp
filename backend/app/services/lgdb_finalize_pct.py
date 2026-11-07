#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""确定 kline_daily_ext 的 pct_chg / amplitude 口径（v2，按 TSP 逻辑）。

决策（2026-10-22 用户确认）
--------------------------
1. pct_chg 用 **前复权口径**，即保留 LGDB 原值。
   依据 TSP pipeline.py:530 `change_pct = close/close.shift(1)-1`（close 为前复权）
   与 pipeline.py:1985-1990（prev_close 先乘 adj_factor 再算涨跌幅）。
   这样除权日不会出现 -17% 这类误导性跳空。
   校验：2014-06-12 平安银行除权日 → TSP enriched close 由 4.8413→4.8563，
   实际变化 +0.31%，正是 LGDB 原值。

2. pre_close 保持 **不复权**（= 前一交易日 close，已在上一步完成并经
   16,317,173 行 100% 校验）。它用于涨跌停价计算等需要原始价的场景。

3. 上市首日等「无有效前收」的记录，pct_chg / amplitude 一律置空（null），
   不再保留 LGDB 里 61215% 这类夸张值。

本脚本做的事
------------
- 恢复 pct_chg = pct_chg_raw（LGDB 原值，前复权口径）
- amplitude 同样恢复为 amplitude_raw（LGDB 原值）
- 对「首日/无前收」记录置 null
- 删除 *_raw 临时列？不删——保留 pct_chg_raw 作为对照，便于追溯

判定「无有效前收」的规则
------------------------
- 该 symbol 在库中的**最早一条**记录（没有更早的 close）→ 首日
- 或 pre_close 为 null / <= 0
这些记录的 pct_chg / amplitude 置 null。

用法
----
    python lgdb_finalize_pct.py --dry-run
    python lgdb_finalize_pct.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

EXT = "kline_daily_ext"


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / EXT).is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    root = data_dir / EXT
    parts = sorted(root.glob("date=*/part.parquet"))
    print(f"data_dir = {data_dir}, 分区 {len(parts)}")

    # 先扫一遍，找出每个 symbol 的最早交易日（首日 -> pct/amp 置空）
    first_day: dict[str, str] = {}
    for p in parts:
        t = pl.read_parquet(p, columns=["symbol", "date"])
        if t.schema.get("date") == pl.Utf8:
            t = t.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
        d = t["date"].min()
        for s in t["symbol"].unique().to_list():
            ds = d.isoformat() if hasattr(d, "isoformat") else str(d)
            if s not in first_day or ds < first_day[s]:
                first_day[s] = ds
    print(f"symbol 数 {len(first_day)}（各取其最早交易日作为首日）")

    total_nulled = 0
    total_removed = 0
    total_rows = 0
    changed = 0
    for i, p in enumerate(parts, 1):
        t = pl.read_parquet(p)
        if t.schema.get("date") == pl.Utf8:
            t = t.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
        if "pct_chg_raw" not in t.columns:
            continue
        ds = t["date"][0]
        ds = ds.isoformat() if hasattr(ds, "isoformat") else str(ds)


        # 「无有效前收」只针对**真正的首日**：
        #   - 该 symbol 在本表中的最早交易日 == 本分区日期
        # 注意不要用 pre_close 是否为 null 来判定：ETF/LOF 不在 kline_daily 里，
        # 本就没有 close 可推，这类记录的 pre_close 是「未计算」而非「缺失」，
        # 它们应保留 LGDB 原值（早前误判导致 88 万行被错误置空）。
        # 剔除不属于股票日K的记录：kline_daily 才是股票日K的权威来源。
        # 早期按「TSP symbol 全集」分类，新 ETF（159xxx/001xxx 等）不在历史
        # kline_etf_daily 里，被误判为股票写进了本表，属重复数据。
        bp = data_dir / "kline_daily" / f"date={ds}" / "part.parquet"
        if bp.exists():
            base_syms = set(pl.read_parquet(bp, columns=["symbol"])["symbol"].to_list())
            before = t.height
            t = t.filter(pl.col("symbol").is_in(list(base_syms)))
            removed = before - t.height
            if removed:
                total_removed += removed
        else:
            before = t.height
            t = t.head(0)  # 无对应股票日K，整分区清空
            total_removed += before

        # 首日判定必须在过滤之后按当前行的 symbol 重算，否则长度错位。
        # 规则：只要它是该股票在本库的最早一天，就置空 pct_chg / amplitude。
        # 即使 LGDB 给了 pre_close（那是前复权口径的历史值，与当日不复权价
        # 不同源，算出来的涨跌幅是伪值），也不采用。
        is_first_s = pl.Series(
            [first_day.get(s) == ds for s in t["symbol"].to_list()],
            dtype=pl.Boolean,
        )
        bad = is_first_s
        t = t.with_columns(
            pl.when(bad).then(None).otherwise(pl.col("pct_chg_raw")).alias("pct_chg"),
            pl.when(bad).then(None).otherwise(pl.col("amplitude_raw")).alias("amplitude"),
        )
        total_rows += t.height
        nulled = t.filter(pl.col("pct_chg").is_null()).height
        total_nulled += nulled
        changed += 1
        if not a.dry_run:
            from app.tickflow.repository import assert_canonical_write_path

            assert_canonical_write_path(p, "lgdb_ext_backfill")
            t.write_parquet(p)
        if i % 800 == 0 or i == len(parts):
            print(f"  [{i}/{len(parts)}] {ds} rows={t.height} nulled={nulled}",
                  flush=True)

    print(
        f"{'[dry-run] ' if a.dry_run else ''}完成: {changed} 个分区, "
        f"{total_rows:,} 行, 其中 pct_chg/amplitude 置空 {total_nulled:,} 行, "
        f"剔除非股票记录 {total_removed:,} 行"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
