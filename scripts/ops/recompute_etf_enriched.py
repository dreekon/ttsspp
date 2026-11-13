#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重算指定日期的 `kline_etf_enriched` —— 补完 raw 日K 后必做。

## 为什么必须重算

`/api/kline/daily` 对 ETF 读的是 `kline_etf_enriched`，不是 `kline_etf_daily`
（见 `repository._scan_etf_daily_symbol` → `_etf_enriched_glob`）。
只补 raw 日K 会出现"数据补了但页面还是空"。

## 口径

与 `index_sync._persist_etf_frame` 一致：

    compute_enriched(hist, factors=None, instruments=None)

`instruments=None` 是刻意的：避免给 ETF 套用 A 股涨跌停/连板逻辑。
`factors=None` 表示不复权（ETF 无独立复权表；读取端走 adjust 投影）。

`hist` 取该 symbol 在目标日之前的**本地全量历史**，不是只取当日分区 ——
ma60 等长周期指标需要 warmup，只用当日会算错。

## 用法

    backend/.venv/bin/python scripts/ops/recompute_etf_enriched.py --dates 2026-10-08 2026-10-27
    backend/.venv/bin/python scripts/ops/recompute_etf_enriched.py --dates 2026-10-08 --apply
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.table_reader import partition_parquets  # noqa: E402

DAILY = "kline_etf_daily"
ENRICHED = "kline_etf_enriched"
WARMUP_DAYS = 150


def _load_history(data_dir: Path, symbols: list[str], day: str) -> pl.DataFrame:
    """取目标日及之前 WARMUP_DAYS 自然日的 raw 日K（含当日）。

    逐分区读**全部**数据文件：首写分区落 `part-stream-{i}.parquet`，只认
    `part.parquet` 会让这些交易日整段缺席，ma60 的 warmup 就少了几天。
    """
    end = date.fromisoformat(day)
    start = end - timedelta(days=WARMUP_DAYS)
    frames = []
    for part in sorted((data_dir / DAILY).glob("date=*")):
        try:
            d = date.fromisoformat(part.name[5:])
        except ValueError:
            continue
        if not (start <= d <= end):
            continue
        files = partition_parquets(part)
        if not files:
            continue
        frame = pl.read_parquet(files, missing_columns="insert")
        if "symbol" in frame.columns:
            frame = frame.filter(pl.col("symbol").is_in(symbols))
        if not frame.is_empty():
            frames.append(frame)
    if not frames:
        return pl.DataFrame()
    return pl.concat(frames, how="diagonal_relaxed")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dates", nargs="+", required=True, help="YYYY-MM-DD")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    args = ap.parse_args(argv)

    from app.services.index_sync import compute_enriched

    repo = None
    if args.apply:
        from app.tickflow.repository import DataStore, KlineRepository
        repo = KlineRepository(DataStore(args.data_dir))

    failed = False
    for day in sorted(args.dates):
        part = args.data_dir / DAILY / f"date={day}"
        files = partition_parquets(part)
        if not files:
            print(f"{day}: raw 分区不存在，跳过", file=sys.stderr)
            failed = True
            continue
        raw = pl.read_parquet(files, missing_columns="insert")
        symbols = sorted(set(raw["symbol"].cast(pl.Utf8).to_list()))
        hist = _load_history(args.data_dir, symbols, day)
        if hist.is_empty():
            print(f"{day}: 历史窗口为空，跳过", file=sys.stderr)
            failed = True
            continue

        enriched = compute_enriched(hist, factors=None, instruments=None)
        today = enriched.filter(pl.col("date") == date.fromisoformat(day))
        if today.is_empty():
            print(f"{day}: enriched 计算结果无当日行", file=sys.stderr)
            failed = True
            continue

        seg = {}
        for s in today["symbol"].to_list():
            seg[s[:3]] = seg.get(s[:3], 0) + 1
        print(f"{day}: raw {raw.height} 行 → enriched {today.height} 行  "
              f"(508×{seg.get('508', 0)}, 180×{seg.get('180', 0)})")

        if not args.apply:
            continue
        repo.append_etf_enriched(today, writer="etf_daily_pipeline")
        print(f"{day}: 已写入 {ENRICHED}")

    if not args.apply:
        print("\n[dry-run] 未写盘。确认无误后加 --apply。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
