#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 LGDB 官方文档口径，重算 kline_daily_ext 的派生列。

依据
----
LGDB 供货方自带文档 `D:\\stockdb\\调用方式\\excel\\查看数据.html` 中的日K合并逻辑
（原文摘录，逐字）：

    // 不复权情况下，依然需要把 pre_close 对齐昨日收盘（洗去数据库原有脏数据）
    pre_close = mergedList[i - 1].close;
    ...
    pre_close = first.pre_close || first.open;          // 首日兜底
    mergedItem.pre_close = pre_close;
    if (pre_close) {
      pct_chg   = round((close - pre_close) / pre_close * 100000) / 1000;
      amplitude = round((high - low) / pre_close * 100000) / 1000;
    } else { pct_chg = 0; amplitude = 0; }

    // 「避开数据库二次复权 Bug」——官方明确说明库里 pre_close 是脏数据

结论：数据库里的 pre_close 不可直接使用，必须用**前一交易日的 close** 覆盖；
随后 pct_chg / amplitude 都要基于修正后的 pre_close 重新计算。

本脚本做三件事（严格按依赖顺序）
--------------------------------
1. pre_close  := 前一交易日 close（按 symbol 分组、按 date 排序推进；首日沿用原值）
2. pct_chg    := (close - pre_close)/pre_close*100  四舍五入 3 位
3. amplitude  := (high - low)/pre_close*100         四舍五入 3 位

数据来源：kline_daily（不复权 OHLC，与 TSP 契约一致）提供 close/high/low；
写回目标：kline_daily_ext（新增 pre_close_raw / pct_chg_raw / amplitude_raw
保留 LGDB 原值，便于追溯与回滚）。

其余列（turnover / total_share / total_mv / pe_ttm / pb / vol_ratio / is_st）
本次**不改动**——它们需要独立审计，按“一列一列来”的原则后续单独处理。

用法
----
    python lgdb_recalc_preclose.py --dry-run            # 只统计，不写盘
    python lgdb_recalc_preclose.py --limit 200          # 前 200 个交易日
    python lgdb_recalc_preclose.py                      # 全量
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

TABLE = "kline_daily"
EXT = "kline_daily_ext"
RND = 3  # 官方: /100000 再取 3 位有效（即百分数保留 3 位小数）


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / TABLE).is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def load_all(data_dir: Path, sub: str, cols: list[str]) -> pl.DataFrame:
    """读取整表（按 date 分区逐块读，再垂直拼接）。"""
    root = data_dir / sub
    parts = sorted(root.glob("date=*/part.parquet"))
    if not parts:
        raise SystemExit(f"{root} 无分区")
    frames = []
    for p in parts:
        try:
            t = pl.read_parquet(p)
        except Exception:  # noqa: BLE001
            continue
        keep = [c for c in cols if c in t.columns]
        if "symbol" not in keep or "date" not in keep:
            continue
        t = t.select(keep)
        if "date" in t.columns and t.schema["date"] == pl.Utf8:
            t = t.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
        # 强制数值列类型一致：个别分区 volume 是 Int64，与 Float64 无法 vertical 拼接
        casts = {}
        for c in ("open", "high", "low", "close", "volume", "amount"):
            if c in t.columns:
                casts[c] = pl.Float64
        if casts:
            t = t.cast(casts)
        frames.append(t)
    return pl.concat(frames, how="vertical_relaxed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="只处理前 N 个交易日")
    args = ap.parse_args()

    data_dir = resolve_data_dir()
    print(f"data_dir = {data_dir}")

    print("读取 kline_daily (不复权 OHLC)...")
    base = load_all(data_dir, TABLE, ["symbol", "date", "open", "high", "low", "close"])
    print(f"  {base.height:,} 行, {base['symbol'].n_unique()} 只, "
          f"{base['date'].min()} ~ {base['date'].max()}")

    print("读取 kline_daily_ext...")
    ext = load_all(data_dir, EXT, ["symbol", "date", "pre_close", "pct_chg", "amplitude"])
    print(f"  {ext.height:,} 行")

    if args.limit:
        days = sorted(ext["date"].unique().to_list())[: args.limit]
        ext = ext.filter(pl.col("date").is_in(days))
        base = base.filter(pl.col("date").is_in(days))
        print(f"  [--limit] 只处理 {len(days)} 个交易日")

    # 用 base 的 OHLC 作为计算源（不依赖 ext 自身，避免脏数据自我传播）
    # 显式改名，避免依赖 join 的 suffix 行为（同名列在 polars 中不一定加后缀）
    ext_r = ext.select(
        [
            pl.col("symbol"),
            pl.col("date"),
            pl.col("pre_close").alias("pre_close_lgdb"),
            pl.col("pct_chg").alias("pct_chg_lgdb"),
            pl.col("amplitude").alias("amplitude_lgdb"),
        ]
    )
    calc = base.join(ext_r, on=["symbol", "date"], how="inner")
    print(f"可计算行: {calc.height:,}")

    # 取"前一交易日 close"。
    # 关键：join 之后行序会被打乱，必须先彻底 sort 再 shift，否则 over()
    # 会按错误顺序取到别的交易日（实测曾把 2026-10-21 的 prev 取成 2014 年值）。
    calc = (
        calc.sort(["symbol", "date"])
        .with_columns(
            pl.col("close")
            .shift(1)
            .over("symbol", order_by=["symbol", "date"])
            .alias("prev_close")
        )
        .sort(["symbol", "date"])
    )

    calc = calc.with_columns(
        # 1) pre_close: 优先前一交易日 close；首日用原值，再退化到 open
        pl.coalesce(
            pl.col("prev_close"),
            pl.col("pre_close_lgdb"),
            pl.col("open"),
        ).alias("pre_close_new"),
    ).with_columns(
        # 2)(3) 依赖 pre_close，必须在下一步单独算
        pl.when(pl.col("pre_close_new").is_null() | (pl.col("pre_close_new") == 0))
        .then(pl.lit(0.0))
        .otherwise(
            ((pl.col("close") - pl.col("pre_close_new"))
             / pl.col("pre_close_new") * 100).round(RND)
        )
        .alias("pct_chg_new"),
        pl.when(pl.col("pre_close_new").is_null() | (pl.col("pre_close_new") == 0))
        .then(pl.lit(0.0))
        .otherwise(
            ((pl.col("high") - pl.col("low"))
             / pl.col("pre_close_new") * 100).round(RND)
        )
        .alias("amplitude_new"),
    )

    # 对比统计
    def diff_rate(a: str, b: str, tol: float = 1e-3) -> tuple[int, int]:
        d = calc.filter(pl.col(a).is_not_null() & pl.col(b).is_not_null())
        if d.height == 0:
            return 0, 0
        ok = d.filter(
            ((pl.col(a) - pl.col(b)).abs() / pl.col(b).abs().clip(1e-9)) <= tol
        ).height
        return ok, d.height

    for new, old, label in (
        ("pre_close_new", "pre_close_lgdb", "pre_close"),
        ("pct_chg_new", "pct_chg_lgdb", "pct_chg"),
        ("amplitude_new", "amplitude_lgdb", "amplitude"),
    ):
        ok, tot = diff_rate(new, old)
        print(f"  {label:10s} 与原值一致 {ok:,}/{tot:,} = {ok/tot*100:.2f}%"
              if tot else f"  {label}: 无对比样本")

    if args.dry_run:
        print("\n[dry-run] 样例:")
        print(calc.select(
            ["symbol", "date", "close", "pre_close_lgdb", "pre_close_new",
             "pct_chg_lgdb", "pct_chg_new", "amplitude_lgdb", "amplitude_new"]
        ).filter(pl.col("symbol") == "000001.SZ").tail(5))
        return 0

    # 写回：按 date 分区覆盖 ext，新增 *_raw 保留原值
    print("\n写回 kline_daily_ext ...")
    payload = calc.select(
        [
            pl.col("symbol"),
            pl.col("date"),
            pl.col("pre_close_new").alias("pre_close"),
            pl.col("pre_close_lgdb").alias("pre_close_raw"),
            pl.col("pct_chg_new").alias("pct_chg"),
            pl.col("pct_chg_lgdb").alias("pct_chg_raw"),
            pl.col("amplitude_new").alias("amplitude"),
            pl.col("amplitude_lgdb").alias("amplitude_raw"),
        ]
    )

    ext_root = data_dir / EXT
    written = 0
    by_day = payload.partition_by("date", as_dict=True)
    total = len(by_day)
    for i, (key, g) in enumerate(by_day.items(), 1):
        d = key[0] if isinstance(key, tuple) else key
        ds = d.isoformat() if hasattr(d, "isoformat") else str(d)
        target = ext_root / f"date={ds}" / "part.parquet"
        if not target.parent.is_dir():
            continue
        old = pl.read_parquet(target)
        if old.schema.get("date") == pl.Utf8:
            old = old.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
        # 保留 ext 其余列，替换三列并补充 _raw
        drop = [c for c in ("pre_close", "pct_chg", "amplitude",
                            "pre_close_raw", "pct_chg_raw", "amplitude_raw")
                if c in old.columns]
        merged = old.drop(drop).join(g, on=["symbol", "date"], how="left")
        from app.tickflow.repository import assert_canonical_write_path

        assert_canonical_write_path(target, "lgdb_ext_backfill")
        merged.write_parquet(target)
        written += merged.height
        if i % 200 == 0 or i == total:
            print(f"  [{i}/{total}] {ds} rows={merged.height}", flush=True)

    print(f"完成: 写出 {written:,} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
