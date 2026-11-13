"""live 分层数据生命周期：热保留、归档、过期删除。

规则（与 docs/archive/data-architecture-todo-2026-11-07.md D16 对齐）：
- 最近 N 个交易日：热保留，读取端可直接使用；
- 超过热窗口但未超过归档窗口：移到 `data/archive/live/<table>/`；
- 超过归档窗口：删除归档副本。

canonical 永久保留，本模块只处理 `*_live` 表。所有路径必须落在 data_dir 内，
且只接受 `date=YYYY-MM-DD` 分区；任何异常 fail-closed，不继续删除。
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from app.market_time import cn_today
from app.services import trading_calendar
from app.services.data_catalog import dataset_for_table
from app.services.schema_registry import live_tables
from app.services.table_reader import has_data

logger = logging.getLogger(__name__)

HOT_TRADING_DAYS = 5
ARCHIVE_DAYS = 30


@dataclass(frozen=True)
class RetentionAction:
    kind: str  # archive / delete
    table: str
    day: date
    source: Path
    destination: Path | None = None


def _partition_day(path: Path) -> date | None:
    if not path.is_dir() or not path.name.startswith("date="):
        return None
    try:
        return date.fromisoformat(path.name[5:])
    except ValueError:
        return None


def hot_cutoff(
    data_dir: Path,
    today: date,
    *,
    hot_days: int = HOT_TRADING_DAYS,
) -> date:
    """热窗口起点（含）；日历不可用时退化为自然日近似。"""
    start = today - timedelta(days=hot_days * 3 + 10)
    days = trading_calendar.trading_days(start, today, data_dir)
    if len(days) >= hot_days:
        return days[-hot_days]
    return today - timedelta(days=max(7, hot_days * 2))


def _canonical_published(data_dir: Path, live_table: str, day: date) -> bool:
    """同日 canonical 分区是否已落盘；未发布时 live 是唯一副本，不能动。

    用 `has_data`（任一 `part*.parquet`）而不是只认 `part.parquet`：canonical
    首写落 `part-stream-{i}.parquet` 时，只认后者会判「未发布」，于是 live 副本
    永远不被清理/归档 —— 表现为 archive 目录无限增长，而不是数据丢失，所以
    这个方向是安全的，但会让保留策略静默失效。
    """
    spec = dataset_for_table(live_table)
    if spec is None or not spec.canonical:
        return False
    return has_data(spec.canonical, day, data_dir=data_dir)


def plan_retention(
    data_dir: Path,
    *,
    today: date | None = None,
    hot_days: int = HOT_TRADING_DAYS,
    archive_days: int = ARCHIVE_DAYS,
) -> list[RetentionAction]:
    data_dir = Path(data_dir)
    today = today or cn_today()
    cutoff = hot_cutoff(data_dir, today, hot_days=hot_days)
    delete_before = today - timedelta(days=archive_days)
    archive_root = data_dir / "archive" / "live"
    actions: list[RetentionAction] = []

    for table in live_tables():
        base = data_dir / table
        if not base.is_dir():
            continue
        for entry in sorted(base.glob("date=*")):
            day = _partition_day(entry)
            if day is None or day >= cutoff:
                continue
            if not _canonical_published(data_dir, table, day):
                logger.warning(
                    "跳过 live 生命周期动作: %s date=%s 尚无 canonical 副本", table, day,
                )
                continue
            if day < delete_before:
                actions.append(RetentionAction("delete", table, day, entry))
            else:
                dest = archive_root / table / entry.name
                actions.append(RetentionAction("archive", table, day, entry, dest))

    if archive_root.is_dir():
        for table_dir in sorted(p for p in archive_root.iterdir() if p.is_dir()):
            for entry in sorted(table_dir.glob("date=*")):
                day = _partition_day(entry)
                if day is None or day >= delete_before:
                    continue
                if not _canonical_published(data_dir, table_dir.name, day):
                    logger.warning(
                        "跳过归档副本删除: %s date=%s 尚无 canonical 副本",
                        table_dir.name, day,
                    )
                    continue
                actions.append(
                    RetentionAction("delete", table_dir.name, day, entry)
                )
    return actions


def _validate_under(path: Path, root: Path) -> None:
    resolved = path.resolve()
    if root.resolve() not in resolved.parents and resolved != root.resolve():
        raise ValueError(f"拒绝操作 data_dir 之外的路径: {resolved}")


def run_retention(
    data_dir: Path,
    *,
    today: date | None = None,
    hot_days: int = HOT_TRADING_DAYS,
    archive_days: int = ARCHIVE_DAYS,
    dry_run: bool = True,
) -> dict:
    data_dir = Path(data_dir)
    actions = plan_retention(
        data_dir, today=today, hot_days=hot_days, archive_days=archive_days,
    )
    result = {
        "dry_run": dry_run,
        "hot_cutoff": hot_cutoff(data_dir, today or cn_today(), hot_days=hot_days).isoformat(),
        "archived": 0,
        "deleted": 0,
        "skipped": 0,
        "actions": [
            {
                "kind": action.kind,
                "table": action.table,
                "day": action.day.isoformat(),
                "source": str(action.source),
                "destination": str(action.destination) if action.destination else None,
            }
            for action in actions
        ],
    }
    if dry_run:
        return result

    for action in actions:
        _validate_under(action.source, data_dir)
        if action.kind == "archive":
            assert action.destination is not None
            _validate_under(action.destination, data_dir)
            if action.destination.exists():
                logger.warning("live 归档目标已存在, 跳过: %s", action.destination)
                result["skipped"] += 1
                continue
            action.destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(action.source), str(action.destination))
            result["archived"] += 1
        elif action.kind == "delete":
            shutil.rmtree(action.source)
            result["deleted"] += 1
        else:
            raise ValueError(f"未知 retention 动作: {action.kind}")
    return result


__all__ = [
    "ARCHIVE_DAYS",
    "HOT_TRADING_DAYS",
    "RetentionAction",
    "hot_cutoff",
    "plan_retention",
    "run_retention",
]
