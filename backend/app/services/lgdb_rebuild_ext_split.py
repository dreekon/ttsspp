#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 TSP 权威分类重建三张扩展表的分流（股票 / ETF / 其它基金）。

为什么重做
----------
之前的分类依据是「kline_daily 或 kline_etf_daily 里出现过的 symbol」，
这是**猜测**而非 TSP 的实际判定逻辑，导致：
  * 已废弃的 fund 表（2026-10-23 并入 etf 表）2000-2013 年段 100% 是股票
  * 2014 年后 fund 表仍混入约 7.2 万条股票
  * etf 表混入 560650.SH 等少量非 ETF

TSP 的权威判定在 `tickflow/repository.py::resolve_asset_type`：

    if symbol in get_etf_symbol_set():    return "etf"
    if symbol in get_index_symbol_set():  return "index"
    return "stock"

即按三张维表 `instruments`(stock) / `instruments_etf`(etf) /
`instruments_index`(index) 判定，三表互斥。本脚本严格采用该逻辑：

    stock  -> kline_daily_ext      (与 kline_daily 对齐)
    etf    -> kline_etf_daily_ext  (与 kline_etf_daily 对齐)
    index  -> 丢弃（TSP 指数日K走 kline_index_daily，扩展字段另行处理）
    其它   -> kline_etf_daily_ext (LOF/封闭基金：三张维表都没有的真实基金)

用法
----
    python lgdb_rebuild_ext_split.py --dry-run
    python lgdb_rebuild_ext_split.py
"""
from __future__ import annotations

import argparse
import glob
import shutil
from pathlib import Path

import polars as pl

STOCK_T = "kline_daily_ext"
ETF_T = "kline_etf_daily_ext"
# 2026-10-23: kline_fund_daily_ext 已废弃, LOF/封闭基金并入 kline_etf_daily_ext。
# 故本脚本只需处理 stock / etf 两张表, 分类也只剩两类。


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / STOCK_T).is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def load_kind_map(data_dir: Path) -> dict[str, str]:
    """symbol -> 'stock' | 'etf' | 'index'。

    严格照 TSP `resolve_asset_type` 的判定顺序，但**默认分支必须是 stock**：
        if in etf_set:   etf
        elif in index_set: index
        else:            stock
    之前把默认写成 fund，导致 488 只在 kline_daily 中但不在维表的股票
    被整批错分进基金表。
    注 (2026-10-23 核实): instruments 维表**是收北交所的** (352 只),
    但代码段只有 920xxx —— 北交所旧代码段 (83x/87x/43x/88x) 一只都不在。
    旧注释「TSP 的 instruments 维表根本不收北交所」是错的, 已更正。

    另外补一条事实依据：凡在 kline_daily 里出现过的 symbol 一律按股票处理。
    2026-10-23 起无 fund 类 —— LOF/封闭基金统一进 etf 表（主体日K也在 kline_etf_daily）。
    """
    def syms(sub: str) -> list[str]:
        out: list[str] = []
        for f in glob.glob(str(data_dir / sub / "**" / "*.parquet"), recursive=True):
            try:
                out.extend(
                    pl.read_parquet(f, columns=["symbol"])["symbol"].to_list()
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    m: dict[str, str] = {}
    for s in syms("instruments_etf"):
        m[s] = "etf"
    for s in syms("instruments_index"):
        m.setdefault(s, "index")
    for s in syms("instruments"):
        if s not in m:
            m[s] = "stock"
    # kline_daily 里出现过的一律是股票（含北交所/退市股，维表不收这些）
    for f in glob.glob(str(data_dir / "kline_daily" / "date=*" / "part.parquet")):
        try:
            for s in pl.read_parquet(f, columns=["symbol"])["symbol"].to_list():
                if s not in m:
                    m[s] = "stock"
        except Exception:  # noqa: BLE001
            continue
    return m


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    kind = load_kind_map(data_dir)
    from collections import Counter

    print(f"维表分类: {Counter(kind.values())}")

    # 必须合并**两张原表**的数据再分类：ETF/LOF 的扩展行只存在于 etf 表里,
    # 只看 kline_daily_ext 会把 ETF 数据整批丢掉（实测 etf 归零）。
    by_day: dict[str, list[Path]] = {}
    for tbl in (STOCK_T, ETF_T):
        for p in (data_dir / tbl).glob("date=*/part.parquet"):
            by_day.setdefault(p.parent.name, []).append(p)
    parts = [min(v) for _, v in sorted(by_day.items())]
    print(f"基准分区(三表合并): {len(parts)}")

    # 三张表的新内容先聚合到内存外的临时目录
    tmp = data_dir / ".ext_rebuild_tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    for t in (STOCK_T, ETF_T):
        (tmp / t).mkdir(parents=True, exist_ok=True)

    counts = Counter()
    for i, p in enumerate(parts, 1):
        day = p.parent.name
        frames = []
        for src in by_day[day]:
            try:
                frames.append(pl.read_parquet(src))
            except Exception:  # noqa: BLE001
                continue
        # 三张表列不完全一致（kline_daily_ext 多 3 个 *_raw 列），
        # 先对齐到公共列集合再拼接，否则 polars 报 schema lengths differ。
        # 列集合与列顺序都要统一（kline_daily_ext 列序不同且多 *_raw）
        fixed_cols = [
            "symbol", "date", "pre_close", "pct_chg", "amplitude", "turnover",
            "is_st", "vol_ratio", "total_share", "float_share", "total_mv",
            "float_mv", "pe_ttm", "pb", "volume_hand", "source",
        ]
        norm = []
        for f in frames:
            g = f
            for c in fixed_cols:
                if c not in g.columns:
                    g = g.with_columns(pl.lit(None).alias(c))
            norm.append(g.select(fixed_cols))
        if not norm:
            continue
        t = pl.concat(norm, how="vertical_relaxed").unique(
            subset=["symbol", "date"], keep="last"
        )
        if "date" in t.columns and t.schema["date"] == pl.Utf8:
            t = t.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
        kinds = pl.Series(
            [kind.get(s, "etf") for s in t["symbol"].to_list()], dtype=pl.Utf8
        )
        t = t.with_columns(kinds.alias("_kind"))
        for k, tbl in (("stock", STOCK_T), ("etf", ETF_T)):
            sub = t.filter(pl.col("_kind") == k).drop("_kind")
            if sub.height == 0:
                continue
            d = p.parent.name
            dst = tmp / tbl / d
            dst.mkdir(parents=True, exist_ok=True)
            sub.write_parquet(dst / "part.parquet")
            counts[f"{k}:rows"] += sub.height
            counts[f"{k}:days"] += 1
        counts["index:rows"] += t.filter(pl.col("_kind") == "index").height
        if i % 1000 == 0:
            print(f"  [{i}/{len(parts)}] {dict(counts)}", flush=True)

    print("汇总:", dict(counts))
    if a.dry_run:
        print("[dry-run] 不替换原表")
        shutil.rmtree(tmp, ignore_errors=True)
        return 0

    # 备份 + 替换
    for tbl in (STOCK_T, ETF_T):
        old = data_dir / tbl
        bak = data_dir / f".{tbl}.bak_rebuild"
        from app.tickflow.repository import assert_canonical_write_path

        assert_canonical_write_path(old, "lgdb_ext_backfill")
        if bak.exists():
            shutil.rmtree(bak)
        old.rename(bak)
        (tmp / tbl).rename(old)
        print(f"{tbl}: 已替换（旧表备份到 {bak.name}）")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
