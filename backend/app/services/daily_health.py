"""日K异常及待重算状态。与一次自检报告分离, 缩小检查范围不能解除旧异常。

同一记录只有在日K校验及依赖重算均完成后才移除; 重启/取消/实时刷新不会绕过它。
读取仅 stat + 小 JSON 缓存, 不在策略或行情热路径扫描 Parquet。
"""
from __future__ import annotations

import json
import shutil
import threading
import uuid
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from app.enriched_generation import EnrichedGenerationUnavailableError
from app.market_time import cn_today
from app.services import known_gaps
from app.services.fs_utils import atomic_write_text

ASSET_LABELS = {"stock": "股票", "etf": "ETF", "index": "指数"}
_LOCK = threading.RLock()


class DailyIntegrityError(EnrichedGenerationUnavailableError):
    """已知原始日K异常或其依赖重算未完成, 与暂时正在发布区分。"""


def _path(root: Path) -> Path:
    return Path(root) / "user_data" / "daily_integrity_state.json"


@lru_cache(maxsize=32)
def _read(path: str, mtime: int, size: int) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        if value["version"] != 1 or not isinstance(value["entries"], list):
            raise ValueError("unsupported integrity state")
        for entry in value["entries"]:
            if entry["asset_type"] not in ASSET_LABELS:
                raise ValueError("invalid asset")
            date.fromisoformat(entry["day"])
            if entry["symbol"] is not None and not isinstance(entry["symbol"], str):
                raise ValueError("invalid symbol")
            if (not isinstance(entry["needs_raw"], bool)
                    or not isinstance(entry.get("needs_enriched", True), bool)
                    # kind 只用于展示与定向修复。新增类别（如 symbol_regression）
                    # 不该让整份状态变成「无法读取」—— 2026-11-06 就是这样把
                    # boot 自检的自动修补打挂的：状态里一出现 symbol_regression，
                    # 修补链路读状态即抛 DailyIntegrityError。
                    or not isinstance(entry["kind"], str) or not entry["kind"]
                    or not isinstance(entry["reason"], str)):
                raise ValueError("invalid repair state")
        revisions = value.get("revisions", {})
        if not isinstance(revisions, dict) or any(not isinstance(v, str) for v in revisions.values()):
            raise ValueError("invalid revision")
        return value
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise DailyIntegrityError("日K完整性状态无法读取, 请检查数据目录") from exc


def snapshot(root: Path) -> dict:
    path = _path(root)
    try:
        info = path.stat()
    except FileNotFoundError:
        return {"version": 1, "entries": [], "revisions": {}}
    except OSError as exc:
        raise DailyIntegrityError("日K完整性状态无法读取, 请检查数据目录权限") from exc
    return _read(str(path), info.st_mtime_ns, info.st_size)


def revision(root: Path, asset_type: str = "stock") -> str:
    revisions = snapshot(root).get("revisions", {})
    own = revisions.get(asset_type, "0")
    benchmark = revisions.get("index", "0") if asset_type in {"stock", "etf"} else "0"
    return f"{own}:{benchmark}" if benchmark != "0" else own


def _key(entry: dict):
    return entry["asset_type"], entry["day"], entry["symbol"]


def _closed_day_keys(root: Path, entries: list[dict]) -> set[tuple]:
    """状态里落在权威日历休市日的条目。

    2026-05-04/05 的股票/ETF `missing` 就是这类条目: 指数表混有港股指数,
    它们在 A 股劳动节仍有行情, 旧扫描把该分区当成「当天开市」的证据,
    于是登记了永远补不回来的缺口并锁死计算。日历明确休市时必须丢弃,
    不能只靠修补队列反复取数。
    """
    from app.services.data_integrity import _scan_calendar

    # 与自检共用同一日历口径 (fuyao → 本地 parquet, 按 stat 缓存),
    # 避免「扫描说不开市、状态清理却认为开市」这类分叉。
    calendar = _scan_calendar(Path(root))
    if not calendar:
        return set()
    lo, hi = min(calendar), max(calendar)
    closed = set()
    for entry in entries:
        day = date.fromisoformat(entry["day"])
        if lo <= day <= hi and day not in calendar:
            closed.add(_key(entry))
    return closed


def _save(root: Path, old: dict, entries: list[dict]) -> None:
    closed = _closed_day_keys(root, entries)
    if closed:
        entries = [e for e in entries if _key(e) not in closed]
    entries.sort(key=lambda e: (e["asset_type"], e["day"], e["symbol"] or ""))
    if entries == old["entries"]:
        return
    revisions = dict(old.get("revisions", {}))
    for asset in ASSET_LABELS:
        if ([e for e in entries if e["asset_type"] == asset]
                != [e for e in old["entries"] if e["asset_type"] == asset]):
            revisions[asset] = uuid.uuid4().hex
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"version": 1, "entries": entries, "revisions": revisions}, ensure_ascii=False))


def _entry_accepted(entry: dict, gaps: list[dict] | None = None) -> bool:
    """状态条目是否命中 known-gaps 的 accepted 项。"""
    from app.services.data_integrity import TABLE_FAMILY

    table = {family: name for name, family in TABLE_FAMILY.items()}.get(entry["asset_type"])
    if table is None:
        return False
    symbol = entry["symbol"]
    return known_gaps.is_accepted(
        table,
        date.fromisoformat(entry["day"]),
        entry["kind"],
        (symbol,) if symbol else (),
        gaps=gaps,
    )


def _issue_accepted(issue, gaps: list[dict] | None = None) -> bool:
    return known_gaps.is_accepted(
        issue.table, issue.day, issue.kind, issue.symbols, gaps=gaps,
    )


def _symbol_regression_is_stale(entry: dict, *, today: date | None = None) -> bool:
    """品种回归是覆盖观测, 不是坏数据; 超出自动修复窗口后只报告、不阻断。

    2026-11-06 事故: 30 天自检把 10-08 起的历史少品种重新写回状态, 这些
    源缺口重拉也补不回来, 却再次把 stock/etf 计算锁死。窗口内的新事故仍
    按未登记问题处理(记录 + 阻断 + 可修复), 只有过期观测降级为报告。
    """
    if entry.get("kind") != "symbol_regression":
        return False
    from app.services.data_integrity import within_auto_repair_window

    return not within_auto_repair_window(
        date.fromisoformat(entry["day"]), today=today,
    )


def _issue_entries(issues, gaps: list[dict] | None = None) -> dict:
    from app.services.data_integrity import TABLE_FAMILY

    found = {}
    for issue in issues:
        if issue.kind == "unconfirmed":
            continue
        if _issue_accepted(issue, gaps):
            continue
        for symbol in issue.symbols or (None,):
            entry = {"asset_type": TABLE_FAMILY[issue.table], "day": issue.day.isoformat(),
                     "symbol": symbol, "needs_raw": True, "needs_enriched": True,
                     "kind": issue.kind, "reason": issue.reason}
            found[_key(entry)] = entry
    return found


def record_issues(root: Path, issues) -> None:
    """登记计算中新发现的问题, 不把未检查的日期/股票标记为已校验。"""
    gaps = known_gaps.load_known_gaps()
    found = _issue_entries(issues, gaps)
    if not found:
        return
    with _LOCK:
        old = snapshot(root)
        entries = [
            e for e in old["entries"]
            if _key(e) not in found and not _entry_accepted(e, gaps)
        ]
        _save(root, old, [*entries, *found.values()])


def record_scan(
    root: Path, issues, *, assets: list[str], start: date, end: date,
    today: date | None = None,
) -> None:
    gaps = known_gaps.load_known_gaps()
    found = {
        key: entry for key, entry in _issue_entries(issues, gaps).items()
        if not _symbol_regression_is_stale(entry, today=today)
    }
    with _LOCK:
        old = snapshot(root)
        entries = []
        for entry in old["entries"]:
            if _entry_accepted(entry, gaps) or _symbol_regression_is_stale(entry, today=today):
                continue
            key = _key(entry)
            if key in found:
                continue
            entry = dict(entry)
            if entry["asset_type"] in assets and start.isoformat() <= entry["day"] <= end.isoformat():
                entry["needs_raw"] = False
            entries.append(entry)
        entries.extend(found.values())
        _save(root, old, entries)


def complete(root: Path, asset_type: str, *, start: date, symbols: list[str] | None,
             days: set[date] | None = None) -> None:
    selected_days = {d.isoformat() for d in days} if days is not None else None
    with _LOCK:
        old = snapshot(root)
        entries = [e for e in old["entries"] if not (
            e["asset_type"] == asset_type and e["day"] >= start.isoformat()
            and (selected_days is None or e["day"] in selected_days)
            and (symbols is None or e["symbol"] in symbols)
        )]
        _save(root, old, entries)


def mark_enriched_ready(root: Path, asset_type: str, *, start: date, symbols: list[str] | None,
                        days: set[date] | None = None) -> None:
    """基础指标已经发布; 共享市场统计可读取它们, 对外计算仍等整个修补完成。"""
    selected_days = {d.isoformat() for d in days} if days is not None else None
    with _LOCK:
        old = snapshot(root)
        entries = []
        for item in old["entries"]:
            entry = dict(item)
            if (entry["asset_type"] == asset_type and entry["day"] >= start.isoformat()
                    and (selected_days is None or entry["day"] in selected_days)
                    and (symbols is None or entry["symbol"] in symbols)):
                entry.update(needs_raw=False, needs_enriched=False)
            entries.append(entry)
        _save(root, old, entries)


def clear_assets(root: Path, assets: set[str]) -> None:
    """仅随明确的清除数据操作清理对应状态。"""
    with _LOCK:
        if assets == set(ASSET_LABELS):
            path = _path(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps({"version": 1, "entries": [],
                "revisions": {asset: uuid.uuid4().hex for asset in assets}}))
            return
        old = snapshot(root)
        _save(root, old, [e for e in old["entries"] if e["asset_type"] not in assets])


def assert_usable(
    root: Path, asset_type: str = "stock", *, symbols: list[str] | None = None, end: date | None = None,
    enriched_only: bool = False,
) -> None:
    end = end or date.max
    gaps = known_gaps.load_known_gaps()
    for entry in snapshot(root)["entries"]:
        if _entry_accepted(entry, gaps):
            # 已登记为 accepted 的源缺口不阻断计算；未登记的问题（包括新的
            # symbol_regression）仍然照常报错，避免把新事故误当成已知状态。
            continue
        if _symbol_regression_is_stale(entry):
            # 过期观测无法自动修复，也不该永久锁死计算；保留在报告里即可。
            continue
        if enriched_only and not entry["needs_raw"] and not entry.get("needs_enriched", True):
            continue
        dependency = entry["asset_type"] == "index" and asset_type in {"stock", "etf"}
        if ((entry["asset_type"] == asset_type or dependency) and entry["day"] <= end.isoformat()
                and (dependency or symbols is None or entry["symbol"] is None or entry["symbol"] in symbols)):
            raise DailyIntegrityError(
                f"{ASSET_LABELS[entry['asset_type']]}日K在 {entry['day']} 有未完成修补或重算, "
                "请到 数据→自检/修补 完成后再计算"
            )


def _prune_entries(
    entries: list[dict],
    *,
    today: date,
    stale_days: int,
    gaps: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    """删除 accepted 缺口与超过扫描窗口的 symbol_regression 观测。"""
    cutoff = today - timedelta(days=stale_days)
    kept: list[dict] = []
    stats = {"accepted": 0, "stale": 0, "dropped_sample": []}
    for entry in entries:
        reason = None
        if _entry_accepted(entry, gaps):
            reason = "accepted"
        elif entry["kind"] == "symbol_regression" and date.fromisoformat(entry["day"]) < cutoff:
            # 品种回归是覆盖观测，不是坏数据；超出自动扫描窗口后既不会再被
            # 检测到，也不应继续阻断计算。近期未登记的仍保留（未登记仍红）。
            reason = "stale"
        if reason:
            stats[reason] += 1
            if len(stats["dropped_sample"]) < 20:
                stats["dropped_sample"].append({
                    "asset_type": entry["asset_type"], "day": entry["day"],
                    "symbol": entry["symbol"], "kind": entry["kind"], "reason": reason,
                })
            continue
        kept.append(entry)
    return kept, stats


def prune_stale_state(
    root: Path,
    *,
    today: date | None = None,
    stale_days: int = 7,
    dry_run: bool = False,
) -> dict:
    """一次性清理存量状态：accepted 缺口 + 过期 symbol_regression + 休市日条目。

    `dry_run=True` 只返回统计，不写盘。真正写盘前会保留一份
    `daily_integrity_state.json.bak-<时间>` 备份。
    """
    today = today or cn_today()
    gaps = known_gaps.load_known_gaps()
    with _LOCK:
        old = snapshot(root)
        kept, stats = _prune_entries(
            old["entries"], today=today, stale_days=stale_days, gaps=gaps,
        )
        closed = _closed_day_keys(root, kept)
        if closed:
            stats["closed"] = len(closed)
            stats["closed_sample"] = [
                {"asset_type": e["asset_type"], "day": e["day"], "symbol": e["symbol"],
                 "kind": e["kind"], "reason": "closed"}
                for e in kept if _key(e) in closed
            ][:20]
            kept = [e for e in kept if _key(e) not in closed]
        result = {
            "before": len(old["entries"]),
            "after": len(kept),
            **stats,
            "dry_run": dry_run,
        }
        if dry_run or kept == old["entries"]:
            return result
        path = _path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        backup = path.with_name(path.name + f".bak-{datetime.now():%Y%m%d%H%M%S}")
        shutil.copy2(path, backup)
        _save(root, old, kept)
        result["backup"] = str(backup)
        return result
