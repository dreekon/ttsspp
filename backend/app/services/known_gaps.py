"""人工登记的已知数据缺口：读取与匹配。

`docs/known-gaps.yaml` 只登记「已确认、暂不自动修复」的缺口。本模块把
integrity issue 与登记项做只读匹配，供 `data_integrity` / `daily_health`
决定是否降级为 `accepted`。未登记、或 `status` 不是 `accepted` 的缺口仍按
普通问题处理。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

logger = logging.getLogger(__name__)

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "docs" / "known-gaps.yaml"


@lru_cache(maxsize=8)
def _read_gaps(path: str, mtime_ns: int, size: int) -> tuple[dict, ...]:
    try:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — 登记文件损坏不能阻断数据计算
        logger.warning("读取 known gaps 失败 %s: %s", path, exc)
        return ()
    gaps = payload.get("gaps", payload) if isinstance(payload, dict) else payload
    if not isinstance(gaps, list):
        return ()
    return tuple(dict(item) for item in gaps if isinstance(item, dict))


def load_known_gaps(path: Path | None = None) -> list[dict]:
    """读取登记项；文件不存在或不可读时返回空列表（不视为故障）。"""
    target = Path(path) if path is not None else DEFAULT_PATH
    try:
        info = target.stat()
    except OSError:
        return []
    return [dict(item) for item in _read_gaps(str(target), info.st_mtime_ns, info.st_size)]


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            return None
    return None


def _as_text_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if item]
    return []


def _symbol_matches(symbol: str, exact: set[str], prefixes: tuple[str, ...]) -> bool:
    return symbol in exact or bool(prefixes and symbol.startswith(prefixes))


def matching_gap(
    table: str,
    day: date,
    kind: str,
    symbols: Iterable[str] = (),
    *,
    gaps: list[dict] | None = None,
) -> dict | None:
    """返回命中且 `status: accepted` 的登记项；未命中返回 None。

    匹配规则：
    - `table` 必须精确相等；
    - `kind` 可选，支持字符串或列表；
    - `since` / `until` 为含端点的日期区间；
    - `symbols` 精确列表、`symbol_prefixes` 前缀列表；两者都不写表示不限品种；
    - 多品种 issue 必须**全部**命中才算 accepted，避免用一条缺口掩盖新增品种。
    """
    loaded = load_known_gaps() if gaps is None else gaps
    issue_symbols = tuple(symbols)
    for gap in loaded:
        if str(gap.get("status", "")).lower() != "accepted":
            continue
        if gap.get("table") != table:
            continue
        kinds = gap.get("kind")
        if kinds is not None:
            allowed = set(_as_text_list(kinds))
            if allowed and kind not in allowed:
                continue

        since_raw = gap.get("since")
        if since_raw is not None:
            since = _as_date(since_raw)
            if since is None or day < since:
                continue
        until_raw = gap.get("until")
        if until_raw is not None:
            until = _as_date(until_raw)
            if until is None or day > until:
                continue

        exact = set(_as_text_list(gap.get("symbols")))
        prefixes = tuple(_as_text_list(gap.get("symbol_prefixes")))
        if not exact and not prefixes:
            return gap
        if not issue_symbols:
            continue
        if all(_symbol_matches(symbol, exact, prefixes) for symbol in issue_symbols):
            return gap
    return None


def is_accepted(
    table: str,
    day: date,
    kind: str,
    symbols: Iterable[str] = (),
    *,
    gaps: list[dict] | None = None,
) -> bool:
    return matching_gap(table, day, kind, symbols, gaps=gaps) is not None
