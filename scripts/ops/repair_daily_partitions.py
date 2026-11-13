#!/usr/bin/env python3
"""日K 分区品种审计与修复（etf/index/stock 三张日K表）。

## 解决的问题

相邻交易日之间品种只应增加, 减少说明某个写入路径把更全的分区换掉了。
2026-11-04 的 `kline_etf_daily` 就从 2176 行掉到 2109 行(丢 87 只 REIT/LOF),
且 `source` 列消失 —— 而管道的 `core_ready` 只看股票 enriched 行数, 全程显示"就绪"。

## 用法

  # 只读审计, 默认看最近 15 个交易日
  backend/.venv/bin/python scripts/ops/repair_daily_partitions.py --audit

  # 指定范围和表
  backend/.venv/bin/python scripts/ops/repair_daily_partitions.py --audit \\
      --tables kline_etf_daily --last 30

  # 修复某一天: 从前一交易日分区把丢失的品种找回来, 合并写入
  backend/.venv/bin/python scripts/ops/repair_daily_partitions.py \\
      --repair 2026-11-04 --table kline_etf_daily --dry-run

  # 确认无误后去掉 --dry-run 真写

## 修复语义(重要)

修复**只能补回品种, 不能凭空造价**。被找回来的品种, 其 OHLCV 从「同一 symbol 在此前
最近一个存在该 symbol 的分区」原样搬运, 并打标 `repair_source=<来源日>`。这样做的
理由与边界:

- 这些品种(REIT/LOF)多为低流动性标的, 停牌或源端当日没推数据时, 沿用前值比留空更
  接近真实, 且**不会污染当日撮合价**(收盘价不变)。
- 但它是**估值口径的近似, 不是当日成交事实**。若当日晚些时候有真实数据补进来,
  `append_etf_daily`(merge, keep="last")会以新数据覆盖, 所以修复不会挡住后续修正。
- 每次修复都写一条 WARNING 到日志并在输出里列出补回的品种, 不接受"悄悄补齐"。

## 退出码

  0 无回归 / 修复成功; 1 存在回归(仅 --audit); 2 参数或环境错误。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services import daily_partition_audit as audit  # noqa: E402
from app.services.table_reader import partition_parquets  # noqa: E402


def _default_data_dir() -> Path:
    return REPO / "data"


def _repair(data_dir: Path, table: str, day: str, *, dry_run: bool) -> int:
    """把 `day` 分区里丢失的品种从前一交易日补回来。"""
    base = data_dir / table
    cur_part = base / f"date={day}"
    cur_files = partition_parquets(cur_part)
    if not cur_files:
        print(f"[ERR] {table} {day} 分区不存在, 无需修复(该日根本没写过)", file=sys.stderr)
        return 2

    days = [d for d in audit.list_partition_days(data_dir, table) if d < day]
    if not days:
        print(f"[ERR] {table} 在 {day} 之前没有任何分区, 无从找回", file=sys.stderr)
        return 2
    prev_day = days[-1]

    diff = audit.diff_day(data_dir, table, day, prev_day)
    if not diff.lost:
        print(f"[OK] {table} {day}: 相对 {prev_day} 没有丢失品种, 无需修复")
        return 0

    cur = pl.read_parquet(cur_files, missing_columns="insert")
    prev = pl.read_parquet(partition_parquets(base / f"date={prev_day}"))

    # 逐个丢失品种往前找最近有它的分区(不限于前一交易日)。
    recovered: list[pl.DataFrame] = []
    still_missing: list[str] = []
    for sym in diff.lost:
        got = None
        for d in reversed(days):
            files = partition_parquets(base / f"date={d}")
            if not files:
                continue
            cand = pl.read_parquet(files, missing_columns="insert").filter(pl.col("symbol") == sym)
            if cand.height:
                got = cand.tail(1).with_columns(
                    pl.lit(d).alias("repair_source"),
                )
                break
        if got is None:
            still_missing.append(sym)
        else:
            recovered.append(got)

    print(f"[INFO] {table} {day}: 相对 {prev_day} 丢失 {len(diff.lost)} 只, "
          f"可找回 {len(recovered)} 只, 无法找回 {len(still_missing)} 只")
    if still_missing:
        print(f"       无法找回: {', '.join(still_missing[:20])}"
              + (" …" if len(still_missing) > 20 else ""))

    if not recovered:
        return 1

    patch = pl.concat(recovered, how="diagonal_relaxed").with_columns(
        pl.col("date").cast(cur["date"].dtype) if "date" in cur.columns else pl.col("date"),
    )
    # 对齐列: 以现存分区为准, 多出来的 repair_source 保留, 缺的补 null。
    merged = pl.concat([cur, patch], how="diagonal_relaxed").unique(
        subset=["symbol"], keep="first",
    ).sort("symbol")

    print(f"[INFO] 修复后行数: {cur.height} → {merged.height}")
    if dry_run:
        print("[DRY-RUN] 未写入。去掉 --dry-run 执行真实写入。")
        for r in recovered[:10]:
            print(f"        {r['symbol'][0]} ← {r['repair_source'][0]}")
        return 1

    out = base / f"date={day}" / "part.parquet"
    tmp = out.with_name(out.name + ".tmp")
    from app.tickflow.repository import assert_canonical_write_path

    writer = {
        "kline_daily": "daily_pipeline",
        "kline_index_daily": "index_pipeline",
        "kline_etf_daily": "etf_daily_pipeline",
    }.get(table)
    assert_canonical_write_path(out, writer)
    merged.write_parquet(tmp)
    tmp.replace(out)
    # 整分区重写后清掉旧分片，否则同一分区里新旧两份并存（重复行）。
    for f in cur_files:
        if f != out:
            f.unlink(missing_ok=True)
    print(f"[DONE] 已写入 {out}")
    print(f"[WARN] 补回的 {len(recovered)} 只使用修复前最近一日的数据(估值口径近似, "
          "非当日成交), 已打标 repair_source 列")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audit", action="store_true", help="只读审计(默认动作)")
    ap.add_argument("--repair", metavar="DAY", help="修复指定日期的分区, 格式 YYYY-MM-DD")
    ap.add_argument("--table", help="--repair 时指定单张表")
    ap.add_argument("--tables", nargs="+", default=list(audit.DAILY_TABLES), help="--audit 时的表清单")
    ap.add_argument("--last", type=int, default=15, help="--audit 只看最近 N 个交易日")
    ap.add_argument("--dry-run", action="store_true", help="--repair 时只打印不写入")
    ap.add_argument("--data-dir", default=str(_default_data_dir()))
    args = ap.parse_args(argv)

    data_dir = Path(args.data_dir)
    if not data_dir.exists():
        print(f"[ERR] data 目录不存在: {data_dir}", file=sys.stderr)
        return 2

    if args.repair:
        if not args.table:
            print("[ERR] --repair 必须配合 --table 指定单张表", file=sys.stderr)
            return 2
        return _repair(data_dir, args.table, args.repair, dry_run=args.dry_run)

    diffs = audit.audit_daily_partitions(data_dir, tables=tuple(args.tables), last=args.last)
    if not diffs:
        print(f"[OK] 最近 {args.last} 个交易日内未发现分区")
        return 0
    print(audit.format_audit(diffs))
    regressions = [d for d in diffs if audit.is_regression(d)]
    print()
    if regressions:
        print(f"[FAIL] {len(regressions)} 个分区存在品种减少, 详见上方 REGRESSION 行")
        print("       修复方式: --repair <日期> --table <表名> --dry-run 先看补回哪些品种")
        return 1
    print("[OK] 所有分区品种只增不减")
    return 0


if __name__ == "__main__":
    sys.exit(main())
