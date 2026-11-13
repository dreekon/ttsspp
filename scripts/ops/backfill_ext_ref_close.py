#!/usr/bin/env python3
"""给已有 ext 分区补 `ref_close` 列（默认只处理最新分区）。

股票 ext：`ref_close = close / (1 + pct_chg/100)`（交易所除权参考价）。
ETF ext：`ref_close = pre_close`（ETF ext 的 pre_close 本身就是参考价）。

默认 dry-run；`--apply` 会先备份再原子替换。历史全量迁移不在本脚本范围，
只用于让最新分区和新增 schema 契约对齐。

用法:
    backend/.venv/bin/python scripts/ops/backfill_ext_ref_close.py
    backend/.venv/bin/python scripts/ops/backfill_ext_ref_close.py --dates 2026-11-05
    backend/.venv/bin/python scripts/ops/backfill_ext_ref_close.py --apply
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.core_rules.ref_price import polars_exchange_ref_close
from app.services.fs_utils import atomic_write_parquet
from app.services.table_reader import partition_parquets  # noqa: E402


def _latest_day(data_dir: Path, table: str) -> str | None:
    days = sorted(
        p.name[5:] for p in (data_dir / table).glob("date=*") if partition_parquets(p)
    )
    return days[-1] if days else None


def with_ref_close(
    ext: pl.DataFrame,
    *,
    etf: bool,
    daily: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """在不改变其它列的前提下插入 `ref_close`（放在 `pre_close` 之后）。"""
    if etf:
        out = ext.with_columns(
            pl.col("pre_close").cast(pl.Float64, strict=False).alias("ref_close")
        )
    else:
        if daily is None or daily.is_empty():
            raise ValueError("股票 ext 补 ref_close 需要 kline_daily 的 close")
        out = (
            ext.join(
                daily.select("symbol", "date", pl.col("close").alias("_close")),
                on=["symbol", "date"],
                how="left",
            )
            .with_columns(
                polars_exchange_ref_close(pl.col("_close"), pl.col("pct_chg")).alias(
                    "ref_close"
                )
            )
            .drop("_close")
        )

    columns = [c for c in out.columns if c != "ref_close"]
    insert_at = columns.index("pre_close") + 1 if "pre_close" in columns else len(columns)
    ordered = [*columns[:insert_at], "ref_close", *columns[insert_at:]]
    return out.select(ordered)


def _daily_partition(data_dir: Path, day: str) -> pl.DataFrame:
    files = partition_parquets(data_dir / "kline_daily" / f"date={day}")
    if not files:
        return pl.DataFrame()
    return pl.read_parquet(files, columns=["symbol", "date", "close"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dates",
        default=None,
        help="逗号分隔的 YYYY-MM-DD；默认两个表各自的最新分区",
    )
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    requested = [d.strip() for d in (args.dates or "").split(",") if d.strip()]
    targets: list[tuple[str, str, bool]] = []
    for table, etf in (("kline_daily_ext", False), ("kline_etf_daily_ext", True)):
        days = requested or [d for d in [_latest_day(args.data_dir, table)] if d]
        targets.extend((table, day, etf) for day in days)

    if not targets:
        print("[ERR] 没有可处理的分区", file=sys.stderr)
        return 2

    for table, day, etf in targets:
        part = args.data_dir / table / f"date={day}"
        files = partition_parquets(part)
        if not files:
            print(f"[SKIP] {table} {day}: 分区不存在")
            continue
        ext = pl.read_parquet(files, missing_columns="insert")
        if "pre_close" not in ext.columns or (not etf and "pct_chg" not in ext.columns):
            print(f"[SKIP] {table} {day}: 缺 pre_close/pct_chg，无法计算")
            continue
        daily = None if etf else _daily_partition(args.data_dir, day)
        out = with_ref_close(ext, etf=etf, daily=daily)
        valid = out["ref_close"].is_not_null().sum()
        print(f"{table} {day}: {ext.height} 行 → ref_close {valid}/{ext.height}")
        if not args.apply:
            continue
        # 整分区重写：读全部分片 → 合并结果落 `part.parquet` → 清掉旧分片，
        # 与 minute_adjust 的「合并回 part.parquet」同语义。只写 part.parquet
        # 而不清分片会让同一分区里旧 ref_close 与新列并存。
        path = args.data_dir / table / f"date={day}" / "part.parquet"
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backups = []
        for f in files:
            bak = f.with_name(f"{f.name}.bak-{stamp}")
            shutil.copy2(f, bak)
            backups.append(bak)
        from app.tickflow.repository import assert_canonical_write_path

        assert_canonical_write_path(path, "lgdb_ext_backfill")
        atomic_write_parquet(out, path)
        for f in files:
            if f != path:
                f.unlink(missing_ok=True)
        print(f"  已写入，备份: {', '.join(str(b) for b in backups)}")

    if not args.apply:
        print("[dry-run] 未写盘（确认后加 --apply）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
