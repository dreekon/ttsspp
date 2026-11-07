#!/usr/bin/env python3
"""live 分层保留策略 CLI。

默认 dry-run；确认后加 --apply。只处理 data/ 下的 *_live 表，
canonical 与历史正式数据不会被动。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.live_retention import (  # noqa: E402
    ARCHIVE_DAYS,
    HOT_TRADING_DAYS,
    run_retention,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="清理/归档 live 分区")
    parser.add_argument("--data-dir", default=str(ROOT / "data"))
    parser.add_argument("--hot-days", type=int, default=HOT_TRADING_DAYS)
    parser.add_argument("--archive-days", type=int, default=ARCHIVE_DAYS)
    parser.add_argument("--apply", action="store_true", help="真正执行（默认 dry-run）")
    args = parser.parse_args()

    result = run_retention(
        Path(args.data_dir),
        hot_days=args.hot_days,
        archive_days=args.archive_days,
        dry_run=not args.apply,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
