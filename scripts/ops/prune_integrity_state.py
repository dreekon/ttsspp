#!/usr/bin/env python3
"""清理 daily_integrity_state.json 中的已接受缺口与过期品种回归。

默认 dry-run；`--apply` 写盘前会保留一份 `.bak-<时间>` 备份。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.market_time import cn_today
from app.services import daily_health


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--today", type=date.fromisoformat, default=None)
    parser.add_argument("--stale-days", type=int, default=7)
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    args = parser.parse_args()

    stats = daily_health.prune_stale_state(
        args.data_dir,
        today=args.today or cn_today(),
        stale_days=args.stale_days,
        dry_run=not args.apply,
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
