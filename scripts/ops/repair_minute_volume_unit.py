#!/usr/bin/env python3
"""分钟K 成交量单位修复（股 → 手, ÷100）。

## 解决什么

`kline_minute` 的 volume 契约是「手」。2026-11-08 全表对账（逐分区
`sum(volume)` vs 同日 `kline_daily.volume`）发现两类分区被写成了「股」,
量级整体放大 100 倍:

1. **`source IS NULL`**（24,695,132 行 / 48 个分区）
   `data/data_sources/lgdb.yaml` 的 `minute` / `full_minute` 数据集漏了
   `transforms.volume: value / 100`（`daily` / `realtime` 都有）。LGDB 分钟K
   是「股」，于是走常规分钟同步写入的行全部放大了 100 倍。
   典型: 2026-09-10 ~ 2026-09-29、2026-10-27 ~ 2026-11-06 的全市场分区，
   以及 2026-08-24 ~ 2026-10-23 每日 1~3 只零星标的。

2. **`source = 'gtimg'` 且 symbol 属 688/689**（1,051,095 行 / 16 个分区）
   `services/gtimg_minute.fetch_mkline_ohlc` 直接取 `bar[5]` 当「手」，但
   gtimg mkline 对科创板返回的是「股」（688001 全天 8,630,559 vs 日K 86,305 手）。

两处代码/配置已在同一变更中修好（`lgdb.yaml` + `gtimg_minute.py`），本脚本
只负责把已经落错的历史分区改回契约口径。

## 判定方式（不猜）

按 (分区, source, 板块) 分组，用同日 `kline_daily` 做交叉验证：

    ratio = sum(minute.volume) / daily.volume

    ratio ≈ 100  → 该组是「股」，需要 ÷100
    ratio ≈ 1    → 该组已是「手」，跳过
    其它          → 不动，只报告（上游自身异常，例如 LGDB 个别标的原始量就放大）

**不用数值启发式**（CONTRIBUTING §3.1 明令禁止）：只在 ratio 明确落在
[50, 200] 时按 100 倍修正，落不到就跳过并如实报告。

**必须再用「分钟 VWAP 是否落在当日价格区间」做第二道闸**。`ratio ≈ 100`
有两种成因，只有第一种该修：

| 成因 | 分钟 VWAP = Σamount/(Σvolume×100) | 处理 |
|---|---|---|
| 分钟量是股 | 落在当日 [low, high] 内 | ÷100 |
| 日K amount 被放大 100 倍 | ≈ 100×股价，远超 high | **不动**（错在日K，不是分钟） |

实例（2026-11-08 实测）：600010 2025-10-14 分钟 VWAP=3.00（当日 2.88~3.07，
正确），而日K `amount/volume/100`=300.33（错 100 倍）。按 ratio 直接修会把
正确的分钟数据改错。

## 用法

    # 只读审计（默认）
    backend/.venv/bin/python scripts/ops/repair_minute_volume_unit.py --audit

    # 看会改哪些分区、多少行（不落盘）
    backend/.venv/bin/python scripts/ops/repair_minute_volume_unit.py --dry-run

    # 真写（先自动 tar 备份受影响分区）
    backend/.venv/bin/python scripts/ops/repair_minute_volume_unit.py --apply

    # 只处理指定日期
    backend/.venv/bin/python scripts/ops/repair_minute_volume_unit.py --dates 2026-11-06 --dry-run

## 安全边界

- 只改 `kline_minute`，绝不触碰 `kline_etf_minute`（已核对无此问题）。
- 只对 `volume` 做 `/100`，不动 OHLC / amount / source / datetime。
- 写入复用 `kline_sync` 的单写者守卫 + 分钟分区锁 + 原子替换；整分区重写后落
  `part.parquet` 并清掉旧分片（与 `minute_adjust` 的合并语义一致）。
- `--apply` 前把受影响分区打包到 `data/backup/minute_volume_unit-<stamp>.tar.gz`。
- 幂等：修完 ratio 变 ≈1，再跑一次会全部跳过。

## 退出码

  0 成功 / 无需修复; 1 审计发现待修分区（仅 --audit）; 2 参数或环境错误。
"""
from __future__ import annotations

import argparse
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.table_reader import partition_parquets  # noqa: E402

TABLE = "kline_minute"
DAILY_TABLE = "kline_daily"
RATIO_LOW = 50.0
RATIO_HIGH = 200.0
DIVISOR = 100.0


def _default_data_dir() -> Path:
    return REPO / "data"


def _partition_days(base: Path, table: str) -> list[str]:
    return sorted(
        p.name.split("=", 1)[1]
        for p in (base / table).glob("date=*")
        if partition_parquets(p)
    )


def _segment_expr() -> pl.Expr:
    sym = pl.col("symbol")
    return (
        pl.when(sym.str.starts_with("688") | sym.str.starts_with("689"))
        .then(pl.lit("star"))
        .otherwise(pl.lit("other"))
        .alias("_segment")
    )


def _scan_day(base: Path, day: str) -> pl.DataFrame:
    """返回该日待判定的 (symbol, source, segment, minute_volume, daily_volume)。"""
    minute_files = partition_parquets(base / TABLE / f"date={day}")
    daily_files = partition_parquets(base / DAILY_TABLE / f"date={day}")
    if not minute_files or not daily_files:
        return pl.DataFrame()

    minute = pl.read_parquet(minute_files, columns=["symbol", "volume", "amount", "source"])
    daily = pl.read_parquet(
        daily_files, columns=["symbol", "volume", "low", "high"],
    ).rename({"volume": "daily_volume"})

    grouped = (
        minute.with_columns(
            pl.col("source").cast(pl.Utf8).fill_null("").alias("source")
        )
        .group_by(["symbol", "source"])
        .agg(
            pl.col("volume").sum().alias("minute_volume"),
            pl.col("amount").sum().alias("minute_amount"),
        )
    )
    return (
        grouped.join(daily, on="symbol", how="inner")
        .filter((pl.col("daily_volume") > 0) & (pl.col("minute_volume") > 0))
        .with_columns(
            (pl.col("minute_volume") / pl.col("daily_volume")).alias("ratio"),
            # 两个候选均价, 用「哪个落在当日价格区间」反推 volume 的真实单位:
            #   amount / volume         在区间内 → volume 是「股」(需 ÷100)
            #   amount / (volume × 100) 在区间内 → volume 是「手」(不动)
            # 只看与日K的 100 倍比值不够: 日K 自身 amount 出错时也会出现 100 倍。
            (pl.col("minute_amount") / pl.col("minute_volume")).alias("vwap_if_shares"),
            (
                pl.col("minute_amount")
                / (pl.col("minute_volume") * DIVISOR)
            ).alias("vwap_if_lots"),
            _segment_expr(),
        )
        .with_columns(
            (
                pl.col("vwap_if_shares").is_between(
                    pl.col("low") * 0.98, pl.col("high") * 1.02,
                )
            ).alias("shares_confirmed"),
            (
                pl.col("vwap_if_lots").is_between(
                    pl.col("low") * 0.98, pl.col("high") * 1.02,
                )
            ).alias("lots_confirmed"),
        )
    )


def audit(base: Path, days: list[str]) -> pl.DataFrame:
    """按 (date, source, segment) 汇总 ratio 中位数与待修行数。"""
    rows: list[dict] = []
    for day in days:
        frame = _scan_day(base, day)
        if frame.is_empty():
            continue
        summary = (
            frame.group_by(["source", "_segment"])
            .agg(
                pl.len().alias("symbols"),
                pl.col("ratio").median().alias("median_ratio"),
                (pl.col("ratio").is_between(RATIO_LOW, RATIO_HIGH)).sum().alias("shares_like"),
                (pl.col("ratio").is_between(0.5, 1.5)).sum().alias("lots_like"),
                # 第二道闸: amount/volume 落在当日价格区间 → 确认 volume 是「股」。
                (
                    pl.col("ratio").is_between(RATIO_LOW, RATIO_HIGH)
                    & pl.col("shares_confirmed")
                ).sum().alias("shares_confirmed"),
                # 反向: amount/(volume×100) 落在区间 → 其实已是「手」, 不能动。
                (
                    pl.col("ratio").is_between(RATIO_LOW, RATIO_HIGH)
                    & pl.col("lots_confirmed")
                ).sum().alias("lots_confirmed"),
            )
            .with_columns(pl.lit(day).alias("date"))
        )
        rows.extend(summary.to_dicts())
    if not rows:
        return pl.DataFrame()
    return pl.DataFrame(rows).select(
        [
            "date", "source", "_segment", "symbols", "median_ratio",
            "shares_like", "lots_like", "shares_confirmed", "lots_confirmed",
        ]
    ).sort(["date", "source", "_segment"])


def classify(summary: pl.DataFrame) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """拆成「确定要修」「错在日K（分钟正确）」「需人工看」三组。"""
    if summary.is_empty():
        return pl.DataFrame(), pl.DataFrame(), pl.DataFrame()
    to_fix = summary.filter(
        (pl.col("shares_like") > pl.col("lots_like"))
        & (pl.col("shares_like") > 0)
        & pl.col("median_ratio").is_between(RATIO_LOW, RATIO_HIGH)
        # 第二道闸: 多数标的的 amount/volume 落在当日价格区间, 确认是「股」。
        & (pl.col("shares_confirmed") > pl.col("shares_like") / 2)
    )
    daily_is_wrong = summary.filter(
        (pl.col("shares_like") > 0)
        & pl.col("median_ratio").is_between(RATIO_LOW, RATIO_HIGH)
        & (pl.col("lots_confirmed") > pl.col("shares_like") / 2)
    )
    manual = summary.filter(
        pl.col("median_ratio").is_not_null()
        & ~pl.col("median_ratio").is_between(0.5, 1.5)
        & ~pl.col("median_ratio").is_between(RATIO_LOW, RATIO_HIGH)
    )
    return to_fix, daily_is_wrong, manual


def _target_mask(source: str, segment: str) -> pl.Expr:
    mask = pl.col("source") == source
    if segment == "star":
        mask = mask & (
            pl.col("symbol").str.starts_with("688")
            | pl.col("symbol").str.starts_with("689")
        )
    return mask


def repair_day(
    base: Path, day: str, targets: pl.DataFrame, *, apply: bool
) -> tuple[int, list[str]]:
    """按 (source, segment) 把该日匹配行的 volume 除以 100。返回 (行数, 说明)。

    判定以 (date, source, segment) 组为单位、用日K交叉验证；修正时按同一组
    整组除以 100 —— 不用「逐 symbol 能对上日K」作为修正条件，否则当日新上市
    (日K还没入库) 的标的会被漏掉，同一分区里留下两种单位。
    """
    files = partition_parquets(base / TABLE / f"date={day}")
    if not files:
        return 0, [f"{day}: 分区无数据文件"]
    df = pl.read_parquet(files, missing_columns="insert")
    if "source" not in df.columns:
        return 0, [f"{day}: 分区无 source 列，跳过"]
    df = df.with_columns(pl.col("source").cast(pl.Utf8).fill_null(""))

    hit = pl.lit(False)
    notes: list[str] = []
    for row in targets.filter(pl.col("date") == day).iter_rows(named=True):
        hit = hit | _target_mask(row["source"], row["_segment"])
        notes.append(f"{row['source'] or '<null>'}/{row['_segment']} ratio≈{row['median_ratio']:.1f}")

    if isinstance(hit, bool):
        return 0, [f"{day}: 无匹配目标"]

    changed = df.filter(hit)
    if changed.is_empty():
        return 0, [f"{day}: 无匹配行"]

    out = df.with_columns(
        pl.when(hit).then(pl.col("volume") / DIVISOR).otherwise(pl.col("volume")).alias("volume")
    )
    if not apply:
        return changed.height, notes

    from app.services.kline_sync import (
        _align_minute_columns,
        _assert_writer,
        _atomic_write_parquet,
        _minute_write_lock,
    )

    # 整分区重写：`out` 已经是「全部分片合并 + 换算」的完整结果，直接落
    # `part.parquet` 并清掉旧分片（与 minute_adjust 的合并语义一致）。若仍走
    # `_write_minute_partition`，它只读 `part.parquet` 做基底，stream 分片里的
    # 行会被再写一遍，且旧分片不清除 → 同分区重复行。
    part = base / TABLE / f"date={day}" / "part.parquet"
    merged = _align_minute_columns(out).unique(
        subset=["symbol", "datetime"], keep="last"
    ).sort("symbol", "datetime")
    _assert_writer(TABLE, "minute_pipeline")
    with _minute_write_lock(TABLE, base / TABLE):
        _atomic_write_parquet(merged, part)
        for f in files:
            if f != part:
                f.unlink(missing_ok=True)
    return changed.height, notes


def _backup(base: Path, days: list[str]) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = base / "backup" / f"minute_volume_unit-{stamp}.tar.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w:gz") as tar:
        for day in days:
            # 备份**全部**分片：只备份 part.parquet 时，stream 命名的分区等于没备份。
            for path in partition_parquets(base / TABLE / f"date={day}"):
                tar.add(path, arcname=f"{TABLE}/date={day}/{path.name}")
    return target


def main() -> int:
    ap = argparse.ArgumentParser(description="修复 kline_minute 成交量股→手口径")
    ap.add_argument("--audit", action="store_true", help="只读审计（默认）")
    ap.add_argument("--dry-run", action="store_true", help="显示将修改的行数，不落盘")
    ap.add_argument("--apply", action="store_true", help="真写（自动备份）")
    ap.add_argument("--dates", help="逗号分隔的日期 YYYY-MM-DD；省略则全表")
    ap.add_argument("--data-dir", help="数据目录（默认仓库 data/）")
    args = ap.parse_args()

    base = Path(args.data_dir) if args.data_dir else _default_data_dir()
    if not (base / TABLE).is_dir():
        print(f"[ERR] 找不到 {base / TABLE}", file=sys.stderr)
        return 2

    if args.dates:
        days = [d.strip() for d in args.dates.split(",") if d.strip()]
    else:
        days = _partition_days(base, TABLE)

    t0 = time.time()
    summary = audit(base, days)
    if summary.is_empty():
        print("无可对照数据（缺少 kline_daily 或全部分区为空）")
        return 0

    to_fix, daily_is_wrong, manual = classify(summary)

    print(f"数据目录: {base}")
    print(f"扫描分区: {len(days)}  用时 {time.time() - t0:.1f}s")
    print(f"待修 (date,source,segment) 组: {to_fix.height}")
    if not to_fix.is_empty():
        print(to_fix.group_by(["source", "_segment"]).agg(
            pl.len().alias("days"),
            pl.col("date").min().alias("first"),
            pl.col("date").max().alias("last"),
        ).sort(["source", "_segment"]))
    if not daily_is_wrong.is_empty():
        print("\n分钟量看着像股、但分钟 VWAP 落在当日价格区间 → **错在日K amount**，不动:")
        print(daily_is_wrong)
    if not manual.is_empty():
        print("\n需人工确认（ratio 既非 ~1 也非 ~100，不动）:")
        print(manual)

    if args.audit or (not args.dry_run and not args.apply):
        return 1 if to_fix.height else 0

    fix_days = sorted(set(to_fix["date"].to_list())) if not to_fix.is_empty() else []
    if not fix_days:
        print("无需修复")
        return 0

    if args.apply:
        backup = _backup(base, fix_days)
        print(f"已备份 {len(fix_days)} 个分区 → {backup}")

    total = 0
    for day in fix_days:
        rows, notes = repair_day(base, day, to_fix, apply=args.apply)
        total += rows
        verb = "已修" if args.apply else "将修"
        print(f"{day}: {verb} {rows} 行  [{' ; '.join(notes)}]")

    print(f"\n合计 {total} 行 ({'已写入' if args.apply else 'dry-run 未写入'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
