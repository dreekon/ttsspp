#!/usr/bin/env python3
"""一次性清理 daily_integrity_state.json 中已修复的指数 invalid 条目。

背景：`data_integrity` 现在对 `asset_type=bond 且 volume 为 null` 的指数豁免
成交量判据，2026-11-20 那批债券指数的「成交量缺失」不再复现。但状态文件里
残留的旧 `index/invalid` 条目仍会阻断 compute_regime，需要按**修复后判据**
复判后删除。

复判口径：对每个 `asset_type=index` 且 `kind=invalid` 的条目按 day 分组，
调用 `data_integrity.inspect_daily_partition(root, 'kline_index_daily', day)`
（内部会自动取 axdata bond 名单），再用 `pending_issues` 过滤 accepted；
该日已无未接受问题 → 用 `daily_health.complete` 删除该日 index 条目。

默认 dry-run 只打印统计，`--apply` 才写盘；写盘前复制一份
`daily_integrity_state.json.bak-<时间>` 备份。

用法：
    backend/.venv/bin/python scripts/ops/clean_index_integrity_entries.py          # dry-run
    backend/.venv/bin/python scripts/ops/clean_index_integrity_entries.py --apply  # 写盘
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services import daily_health, data_integrity  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    args = parser.parse_args()

    root = args.data_dir
    entries = daily_health.snapshot(root)["entries"]
    index_invalid = [
        e for e in entries
        if e["asset_type"] == "index" and e["kind"] == "invalid"
    ]
    by_day: dict[date, int] = {}
    for e in index_invalid:
        day = date.fromisoformat(e["day"])
        by_day[day] = by_day.get(day, 0) + 1

    removable: list[date] = []
    kept: list[dict] = []
    for day in sorted(by_day):
        issue = data_integrity.inspect_daily_partition(root, "kline_index_daily", day)
        pending = data_integrity.pending_issues([issue] if issue is not None else [])
        if pending:
            kept.append({"day": day.isoformat(), "reason": pending[0].reason})
        else:
            removable.append(day)

    stats = {
        "index_invalid_entries": len(index_invalid),
        "days": len(by_day),
        "days_removable": [d.isoformat() for d in removable],
        "days_kept": kept,
        "dry_run": not args.apply,
    }

    if args.apply and removable:
        path = daily_health._path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = path.with_name(path.name + f".bak-{datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(path, backup)
        stats["backup"] = str(backup)
        for day in removable:
            daily_health.complete(root, "index", start=day, symbols=None, days={day})
        stats["remaining_index_invalid"] = sum(
            1 for e in daily_health.snapshot(root)["entries"]
            if e["asset_type"] == "index" and e["kind"] == "invalid"
        )

    print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
