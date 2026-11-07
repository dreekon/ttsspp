#!/usr/bin/env python3
"""修复某日扩展表的品种边界（默认 dry-run）。

只做三件事：
1. 股票 ext 只保留 `instruments` 维表内的品种；
2. 被移出的 ETF/LOF 用 LGDB 重新取扩展字段，写入 `kline_etf_daily_ext`
   （不能直接搬股票 ext 的 `pre_close`，两者语义不同）；
3. 维表外且无 ETF 日K的品种只移出股票 ext，不伪造数据。

用法:
    backend/.venv/bin/python scripts/ops/repair_ext_boundary.py --date 2026-11-05
    backend/.venv/bin/python scripts/ops/repair_ext_boundary.py --date 2026-11-05 --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.fs_utils import atomic_write_parquet  # noqa: E402
from app.services.lgdb_daily_ext_backfill import (  # noqa: E402
    SCHEMA,
    fetch_symbol_day,
    load_symbol_sets,
)


def _partition_path(data_dir: Path, table: str, day: str) -> Path:
    return data_dir / table / f"date={day}" / "part.parquet"


def _read_symbols(data_dir: Path, table: str, day: str) -> set[str]:
    path = _partition_path(data_dir, table, day)
    if not path.exists():
        return set()
    return set(pl.read_parquet(path, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())


def _normalize_ext(frame: pl.DataFrame) -> pl.DataFrame:
    for column, dtype in SCHEMA.items():
        if column not in frame.columns:
            frame = frame.with_columns(pl.lit(None, dtype=dtype).alias(column))
    out = frame.select(list(SCHEMA.keys())).cast(SCHEMA)
    if out.schema.get("date") == pl.Utf8:
        out = out.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
    return out.unique(subset=["symbol", "date"], keep="last").sort("symbol")


def _fetch_etf_rows(symbols: list[str], day: str, workers: int) -> list[dict]:
    ymd = day.replace("-", "")
    rows: list[dict] = []

    def _fetch(symbol: str) -> list[dict]:
        return fetch_symbol_day(symbol.split(".")[0], ymd)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for part in pool.map(_fetch, symbols):
            rows.extend(part)
    return rows


def repair(
    data_dir: Path,
    day: str,
    *,
    apply: bool,
    workers: int = 12,
) -> dict:
    stocks, etfs = load_symbol_sets(data_dir)
    stock_ext_path = _partition_path(data_dir, "kline_daily_ext", day)
    etf_ext_path = _partition_path(data_dir, "kline_etf_daily_ext", day)
    if not stock_ext_path.exists():
        raise SystemExit(f"股票 ext 分区不存在: {stock_ext_path}")

    stock_ext = pl.read_parquet(stock_ext_path)
    outside = stock_ext.filter(~pl.col("symbol").is_in(sorted(stocks)))
    kept = stock_ext.filter(pl.col("symbol").is_in(sorted(stocks)))
    moved_etf = sorted(set(outside["symbol"].to_list()) & etfs)
    unknown = sorted(set(outside["symbol"].to_list()) - etfs)

    fetched = _fetch_etf_rows(moved_etf, day, workers) if moved_etf else []
    fetched_symbols = {row["symbol"] for row in fetched}
    still_missing = sorted(set(moved_etf) - fetched_symbols)

    report = {
        "date": day,
        "apply": apply,
        "stock_ext_rows_before": stock_ext.height,
        "stock_ext_rows_after": kept.height,
        "moved_to_etf": len(moved_etf),
        "moved_etf_fetched": len(fetched_symbols),
        "moved_etf_still_missing": still_missing,
        "unknown_dropped": unknown,
        "etf_ext_rows_before": 0,
        "etf_ext_rows_after": 0,
        "backups": [],
    }

    if apply:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        stock_backup = stock_ext_path.with_name(f"{stock_ext_path.name}.bak-{stamp}")
        shutil.copy2(stock_ext_path, stock_backup)
        report["backups"].append(str(stock_backup))
        from app.tickflow.repository import assert_canonical_write_path

        assert_canonical_write_path(stock_ext_path, "lgdb_ext_backfill")
        atomic_write_parquet(kept.sort("symbol"), stock_ext_path)

        if fetched:
            old_etf = (
                pl.read_parquet(etf_ext_path)
                if etf_ext_path.exists()
                else pl.DataFrame()
            )
            report["etf_ext_rows_before"] = old_etf.height
            if old_etf.is_empty():
                merged = _normalize_ext(pl.DataFrame(fetched))
            else:
                merged = _normalize_ext(
                    pl.concat(
                        [old_etf, pl.DataFrame(fetched)],
                        how="diagonal_relaxed",
                    )
                )
            if etf_ext_path.exists():
                etf_backup = etf_ext_path.with_name(f"{etf_ext_path.name}.bak-{stamp}")
                shutil.copy2(etf_ext_path, etf_backup)
                report["backups"].append(str(etf_backup))
            etf_ext_path.parent.mkdir(parents=True, exist_ok=True)
            assert_canonical_write_path(etf_ext_path, "lgdb_ext_backfill")
            atomic_write_parquet(merged, etf_ext_path)
            report["etf_ext_rows_after"] = merged.height
    else:
        old_etf = (
            pl.read_parquet(etf_ext_path)
            if etf_ext_path.exists()
            else pl.DataFrame()
        )
        report["etf_ext_rows_before"] = old_etf.height
        report["etf_ext_rows_after"] = old_etf.height + len(fetched_symbols)

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    parser.add_argument("--workers", type=int, default=12, help="LGDB 取数并发")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2

    report = repair(args.data_dir, args.date, apply=args.apply, workers=args.workers)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(
        f"{report['date']}: stock_ext {report['stock_ext_rows_before']} → "
        f"{report['stock_ext_rows_after']}；移出 ETF {report['moved_to_etf']} 只，"
        f"LGDB 取到 {report['moved_etf_fetched']} 只"
    )
    print(
        f"  etf_ext {report['etf_ext_rows_before']} → {report['etf_ext_rows_after']}；"
        f"仍缺 {len(report['moved_etf_still_missing'])} 只"
    )
    if report["unknown_dropped"]:
        print(f"  维表外移出: {', '.join(report['unknown_dropped'])}")
    if report["backups"]:
        print("  备份: " + ", ".join(report["backups"]))
    else:
        print("  dry-run: 未写盘（确认后加 --apply）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
