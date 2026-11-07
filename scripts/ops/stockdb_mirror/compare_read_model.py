#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读模型双跑对账（D14）。

比较「已发布快照水位」与「当前 stockdb 实时水位」：
- `rows`：两边都有值时要求相等；任一侧为 null（如分钟表 len 超时）则跳过该表行数；
- `max_date`：两边都有值时要求相等；
- `snapshot_id`：只记录，不参与通过判定（它是水位摘要，不是数据内容）。

通过后写 `snapshot/compare/latest.json`，TSP 的 `/api/data/read-model` 会展示；
失败返回 2，调用方据此保持 `TSP_READ_MODEL_MODE=off`。

用法：
    python3 compare_read_model.py --base /vol1/1000/appdata/stockdb/snapshot
    python3 compare_read_model.py --left history/<id>.json --right current.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import table_watermark as tw

CST = timezone(timedelta(hours=8))


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def compare(left: dict, right: dict) -> dict:
    checks: list[dict] = []
    lt = left.get("tables", {})
    rt = right.get("tables", {})
    for table in sorted(set(lt) | set(rt)):
        a = lt.get(table) or {}
        b = rt.get(table) or {}
        rows_ok = None
        if a.get("rows") is not None and b.get("rows") is not None:
            rows_ok = a["rows"] == b["rows"]
        date_ok = None
        if a.get("max_date") and b.get("max_date"):
            date_ok = a["max_date"] == b["max_date"]
        ok = all(v is not False for v in (rows_ok, date_ok))
        checks.append(
            {
                "table": table,
                "ok": ok,
                "rows_left": a.get("rows"),
                "rows_right": b.get("rows"),
                "rows_equal": rows_ok,
                "max_date_left": a.get("max_date"),
                "max_date_right": b.get("max_date"),
                "max_date_equal": date_ok,
            }
        )
    failed = [item["table"] for item in checks if not item["ok"]]
    return {
        "checked_at": datetime.now(CST).isoformat(timespec="seconds"),
        "left_snapshot_id": left.get("snapshot_id"),
        "right_snapshot_id": right.get("snapshot_id"),
        "passed": not failed,
        "failed_tables": failed,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="读模型双跑对账")
    parser.add_argument("--base", default=os.environ.get("STOCKDB_SNAPSHOT_DIR", str(tw.DEFAULT_BASE)))
    parser.add_argument("--url", default=os.environ.get("STOCKDB_URL", tw.DEFAULT_URL))
    parser.add_argument("--left", default=None, help="左侧快照 JSON（默认 current.json）")
    parser.add_argument("--right", default=None, help="右侧快照 JSON（默认实时采集）")
    parser.add_argument("--len-timeout", type=float, default=1800.0)
    parser.add_argument("--key-timeout", type=float, default=120.0)
    args = parser.parse_args(argv)

    base = Path(args.base)
    left_path = Path(args.left) if args.left else base / "current.json"
    if not left_path.exists():
        print(f"[FAIL] 左侧快照不存在: {left_path}", file=sys.stderr)
        return 2
    left = _read(left_path)
    if args.right:
        right = _read(Path(args.right))
    else:
        right = tw.collect(args.url, len_timeout=args.len_timeout, key_timeout=args.key_timeout)

    report = compare(left, right)
    report["left_path"] = str(left_path)
    report["right_path"] = args.right or args.url
    out = base / "compare" / f"{datetime.now(CST).strftime('%Y%m%dT%H%M%S')}.json"
    _atomic_json(out, report)
    _atomic_json(base / "compare" / "latest.json", report)

    if report["passed"]:
        print(f"[ok] 对账通过，{len(report['checks'])} 张表 -> {out}")
        return 0
    print(f"[FAIL] 对账失败，{len(report['failed_tables'])} 张表不一致 -> {out}", file=sys.stderr)
    for table in report["failed_tables"]:
        print(f"  - {table}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
