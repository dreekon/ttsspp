#!/usr/bin/env python3
"""修复某日扩展表的品种边界（默认 dry-run）。

只做三件事：
1. 股票 ext 只保留 `instruments` 维表内的品种；
2. 被移出的 ETF/LOF 用 AxData `daily` 重新取扩展字段，写入 `kline_etf_daily_ext`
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
from datetime import date, datetime
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.fs_utils import atomic_write_parquet  # noqa: E402
from app.services.kline_ext_schema import SCHEMA, load_symbol_sets  # noqa: E402
from app.services.table_reader import partition_parquets  # noqa: E402


def _partition_dir(data_dir: Path, table: str, day: str) -> Path:
    return data_dir / table / f"date={day}"


def _read_symbols(data_dir: Path, table: str, day: str) -> set[str]:
    files = partition_parquets(_partition_dir(data_dir, table, day))
    if not files:
        return set()
    return set(pl.read_parquet(files, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())


def _normalize_ext(frame: pl.DataFrame) -> pl.DataFrame:
    for column, dtype in SCHEMA.items():
        if column not in frame.columns:
            frame = frame.with_columns(pl.lit(None, dtype=dtype).alias(column))
    out = frame.select(list(SCHEMA.keys())).cast(SCHEMA)
    if out.schema.get("date") == pl.Utf8:
        out = out.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
    return out.unique(subset=["symbol", "date"], keep="last").sort("symbol")


def _fetch_etf_rows(symbols: list[str], day: str) -> list[dict]:
    """用 AxData `daily` 取该日扩展字段，只留被移出的标的。

    取数与口径全部复用 `axdata_daily_ext`（与每日管道同一路径），本脚本不再
    自带一套换算 —— 否则修数脚本写出来的分区会和管道写的不是同一个口径。
    """
    from app.plugins.axdata.client import AxDataClient
    from app.services import axdata_daily_ext

    wanted = set(symbols)
    client = AxDataClient()
    try:
        rows = axdata_daily_ext.fetch_day_rows(client, date.fromisoformat(day))
    finally:
        client.close()
    frame = axdata_daily_ext.rows_to_ext(rows)
    if frame.is_empty():
        return []
    kept = frame.filter(pl.col("symbol").is_in(sorted(wanted)))
    kept = kept.with_columns(pl.col("date").dt.strftime("%Y-%m-%d"))
    return kept.to_dicts()


def repair(
    data_dir: Path,
    day: str,
    *,
    apply: bool,
) -> dict:
    stocks, etfs = load_symbol_sets(data_dir)
    stock_dir = _partition_dir(data_dir, "kline_daily_ext", day)
    etf_dir = _partition_dir(data_dir, "kline_etf_daily_ext", day)
    stock_files = partition_parquets(stock_dir)
    etf_files = partition_parquets(etf_dir)
    if not stock_files:
        raise SystemExit(f"股票 ext 分区不存在: {stock_dir}")

    stock_ext = pl.read_parquet(stock_files)
    outside = stock_ext.filter(~pl.col("symbol").is_in(sorted(stocks)))
    kept = stock_ext.filter(pl.col("symbol").is_in(sorted(stocks)))
    moved_etf = sorted(set(outside["symbol"].to_list()) & etfs)
    unknown = sorted(set(outside["symbol"].to_list()) - etfs)

    fetched = _fetch_etf_rows(moved_etf, day) if moved_etf else []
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
        from app.tickflow.repository import assert_canonical_write_path

        stock_ext_path = data_dir / "kline_daily_ext" / f"date={day}" / "part.parquet"
        for f in stock_files:
            stock_backup = f.with_name(f"{f.name}.bak-{stamp}")
            shutil.copy2(f, stock_backup)
            report["backups"].append(str(stock_backup))
        assert_canonical_write_path(stock_ext_path, "lgdb_ext_backfill")
        atomic_write_parquet(kept.sort("symbol"), stock_ext_path)
        for f in stock_files:
            if f != stock_ext_path:
                f.unlink(missing_ok=True)

        if fetched:
            old_etf = pl.read_parquet(etf_files) if etf_files else pl.DataFrame()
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
            etf_ext_path = data_dir / "kline_etf_daily_ext" / f"date={day}" / "part.parquet"
            for f in etf_files:
                etf_backup = f.with_name(f"{f.name}.bak-{stamp}")
                shutil.copy2(f, etf_backup)
                report["backups"].append(str(etf_backup))
            etf_dir.mkdir(parents=True, exist_ok=True)
            assert_canonical_write_path(etf_ext_path, "lgdb_ext_backfill")
            atomic_write_parquet(merged, etf_ext_path)
            for f in etf_files:
                if f != etf_ext_path:
                    f.unlink(missing_ok=True)
            report["etf_ext_rows_after"] = merged.height
    else:
        old_etf = pl.read_parquet(etf_files) if etf_files else pl.DataFrame()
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
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2

    report = repair(args.data_dir, args.date, apply=args.apply)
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
