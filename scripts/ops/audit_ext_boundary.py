#!/usr/bin/env python3
"""扩展表品种边界审计（只读）。

回答三个问题：
1. 股票 ext 里混入了多少非股票（ETF/LOF 或维表外品种）；
2. 股票日K里有多少只没有 ext；
3. ETF 日K有多少只没有 ext。

用法:
    backend/.venv/bin/python scripts/ops/audit_ext_boundary.py
    backend/.venv/bin/python scripts/ops/audit_ext_boundary.py --date 2026-11-05
    backend/.venv/bin/python scripts/ops/audit_ext_boundary.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.lgdb_daily_ext_backfill import load_symbol_sets  # noqa: E402
from app.services.table_reader import partition_parquets  # noqa: E402


def _partition_symbols(data_dir: Path, table: str, day: str) -> set[str]:
    files = partition_parquets(data_dir / table / f"date={day}")
    if not files:
        return set()
    return set(pl.read_parquet(files, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())


def _latest_day(data_dir: Path, table: str) -> str | None:
    base = data_dir / table
    if not base.is_dir():
        return None
    days = sorted(p.name[5:] for p in base.glob("date=*") if partition_parquets(p))
    return days[-1] if days else None


def audit(data_dir: Path, day: str | None = None) -> dict:
    stock_day = day or _latest_day(data_dir, "kline_daily")
    etf_day = day or _latest_day(data_dir, "kline_etf_daily")
    stocks, etfs = load_symbol_sets(data_dir)

    stock_daily = _partition_symbols(data_dir, "kline_daily", stock_day) if stock_day else set()
    stock_ext = _partition_symbols(data_dir, "kline_daily_ext", stock_day) if stock_day else set()
    etf_daily = _partition_symbols(data_dir, "kline_etf_daily", etf_day) if etf_day else set()
    etf_ext = _partition_symbols(data_dir, "kline_etf_daily_ext", etf_day) if etf_day else set()

    outside = stock_ext - stocks
    outside_etf = sorted(outside & etfs)
    outside_unknown = sorted(outside - etfs)
    daily_only = sorted(stock_daily - stock_ext)
    etf_missing = sorted(etf_daily - etf_ext)

    return {
        "stock_date": stock_day,
        "etf_date": etf_day,
        "stock_daily": len(stock_daily),
        "stock_ext": len(stock_ext),
        "stock_ext_outside": len(outside),
        "stock_ext_outside_etf": len(outside_etf),
        "stock_ext_outside_unknown": len(outside_unknown),
        "stock_daily_only": len(daily_only),
        "etf_daily": len(etf_daily),
        "etf_ext": len(etf_ext),
        "etf_missing_ext": len(etf_missing),
        "samples": {
            "stock_ext_outside_etf": outside_etf[:15],
            "stock_ext_outside_unknown": outside_unknown[:15],
            "stock_daily_only": daily_only[:15],
            "etf_missing_ext": etf_missing[:15],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--date", help="指定交易日 YYYY-MM-DD；默认取各表最新分区")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--fail-on-boundary", action="store_true", help="存在差集时返回 1")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2

    result = audit(args.data_dir, args.date)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"stock {result['stock_date']}: daily={result['stock_daily']} "
            f"ext={result['stock_ext']} outside={result['stock_ext_outside']} "
            f"(etf={result['stock_ext_outside_etf']}, "
            f"unknown={result['stock_ext_outside_unknown']}) "
            f"daily_only={result['stock_daily_only']}"
        )
        print(
            f"etf   {result['etf_date']}: daily={result['etf_daily']} "
            f"ext={result['etf_ext']} missing_ext={result['etf_missing_ext']}"
        )
        for key, values in result["samples"].items():
            if values:
                print(f"  {key}: {', '.join(values)}")

    has_boundary = any(
        result[key]
        for key in (
            "stock_ext_outside",
            "stock_daily_only",
            "etf_missing_ext",
        )
    )
    return 1 if args.fail_on_boundary and has_boundary else 0


if __name__ == "__main__":
    raise SystemExit(main())
