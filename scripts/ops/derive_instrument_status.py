#!/usr/bin/env python3
"""维表状态 dry-run / 落库（listed / suspended / delisted / placeholder）。

默认只读并打印将要发生的变更；只有显式 `--apply` 才写盘，且写前保留备份。

用法:
    backend/.venv/bin/python scripts/ops/derive_instrument_status.py
    backend/.venv/bin/python scripts/ops/derive_instrument_status.py --family stock --last 25
    backend/.venv/bin/python scripts/ops/derive_instrument_status.py --apply
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.fs_utils import atomic_write_parquet
from app.services.instrument_status import (
    FAMILY_TABLES,
    apply_instrument_status,
    recent_symbols,
    summarize,
)
from app.services.preferences import get_daily_data_provider


def _dimension_path(data_dir: Path, name: str) -> Path:
    base = data_dir / name
    preferred = base / f"{name}.parquet"
    if preferred.exists():
        return preferred
    return base / "part.parquet"


def _run_family(data_dir: Path, family: str, last: int, apply: bool) -> dict:
    dimension, kline = FAMILY_TABLES[family]
    path = _dimension_path(data_dir, dimension)
    if not path.exists():
        return {"family": family, "error": f"维表不存在: {path}"}

    frame = pl.read_parquet(path)
    derived = apply_instrument_status(
        data_dir,
        family,
        frame,
        last=last,
        provider=get_daily_data_provider() if family == "index" else None,
    )
    appeared, latest_day = recent_symbols(
        data_dir, kline, last=1 if family == "index" else last
    )
    summary = summarize(derived)
    coverage = {}
    if "source_coverage" in derived.columns:
        coverage = {
            str(key): int(count)
            for key, count in derived.group_by("source_coverage").len().sort("source_coverage").rows()
        }

    previous = frame.get_column("status") if "status" in frame.columns else None
    changed = (
        int((previous != derived.get_column("status")).sum()) if previous is not None else None
    )
    samples = {}
    for status in ("suspended", "delisted", "placeholder"):
        symbols = (
            derived.filter(pl.col("status") == status)
            .get_column("symbol")
            .cast(pl.Utf8)
            .head(10)
            .to_list()
        )
        samples[status] = symbols

    result = {
        "family": family,
        "table": dimension,
        "path": str(path),
        "kline": kline,
        "window": last,
        "latest_day": latest_day,
        "appeared_symbols": len(appeared),
        "changed_vs_existing": changed,
        **summary,
        "source_coverage": coverage,
        "samples": samples,
        "applied": False,
    }

    if apply:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        shutil.copy2(path, backup)
        atomic_write_parquet(derived, path)
        result.update(applied=True, backup=str(backup))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--family",
        action="append",
        choices=sorted(FAMILY_TABLES),
        help="指定资产族，可重复；默认全部",
    )
    parser.add_argument("--last", type=int, default=25, help="最近 N 个交易日窗口")
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    if args.last < 1:
        parser.error("--last 必须 >= 1")
    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2

    families = args.family or sorted(FAMILY_TABLES)
    results = [_run_family(args.data_dir, family, args.last, args.apply) for family in families]

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0 if all("error" not in item for item in results) else 1

    for item in results:
        if "error" in item:
            print(f"[ERR] {item['family']}: {item['error']}")
            continue
        status = " ".join(f"{key}={value}" for key, value in item["status"].items())
        changed = (
            "n/a" if item["changed_vs_existing"] is None else item["changed_vs_existing"]
        )
        print(
            f"{item['family']:<6} rows={item['rows']} tradable={item['tradable']} "
            f"excluded={item['excluded']} changed={changed} [{status}]"
        )
        print(
            f"       window={item['window']} latest={item['latest_day']} "
            f"appeared={item['appeared_symbols']}"
        )
        if item.get("source_coverage"):
            coverage = " ".join(
                f"{key}={value}" for key, value in item["source_coverage"].items()
            )
            print(f"       source_coverage: {coverage}")
        for status_name, symbols in item["samples"].items():
            if symbols:
                print(f"       {status_name}: {', '.join(symbols)}")
        if item["applied"]:
            print(f"       已写入，备份: {item['backup']}")
        else:
            print("       dry-run: 未写盘（确认后加 --apply）")
    return 0 if all("error" not in item for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
