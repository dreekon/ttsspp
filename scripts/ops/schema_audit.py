#!/usr/bin/env python3
"""只读审计 Parquet schema 漂移。

用法:
    backend/.venv/bin/python scripts/ops/schema_audit.py --table kline_daily --last 20
    backend/.venv/bin/python scripts/ops/schema_audit.py --all --json
    backend/.venv/bin/python scripts/ops/schema_audit.py --all --fail-on-drift

默认只报告，不因历史漂移返回失败；`--fail-on-drift` 时只检查最近 N 个文件
是否符合 `backend/app/services/schema_registry.py` 的契约。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.schema_audit import audit_tables, format_report  # noqa: E402
from app.services.schema_registry import TABLES  # noqa: E402


def _default_data_dir() -> Path:
    return REPO / "data"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--table", action="append", choices=sorted(TABLES), help="指定表，可重复")
    parser.add_argument("--all", action="store_true", help="审计 registry 中全部表")
    parser.add_argument("--last", type=int, default=20, help="最近 N 个文件参与 recent 检查")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument(
        "--fail-on-drift",
        action="store_true",
        help="最近 N 个文件存在 schema 漂移/读取错误时返回 1",
    )
    parser.add_argument("--data-dir", type=Path, default=_default_data_dir())
    args = parser.parse_args(argv)

    if args.all:
        tables = list(TABLES)
    elif args.table:
        tables = args.table
    else:
        parser.error("必须指定 --table 或 --all")
    if args.last < 1:
        parser.error("--last 必须 >= 1")
    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2

    report = audit_tables(args.data_dir, tables, last=args.last)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))

    if args.fail_on_drift and (report["summary"]["drifted"] or report["summary"]["errors"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
