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


def gap_effective_until(gap: dict) -> date | None:
    """登记项的有效截止日；None 表示「永久有效」（只可能来自显式 review_by 未过期）。

    2026-11-10 事故的机制就在这里：`etf-lof-sparse-2026-10-30` 只写了
    `since: 2026-10-30`、没有 `until`，于是它对 10-30 之后的**每一个交易日**
    都成立。12 天后它自动成了 11-10 的通行证 —— 一条为「几只低流动性 LOF」
    写的登记，把一整个交易日的断更降级成了「已接受」。

    也就是说：**开区间的覆盖长度 = 你下次再打开这个文件的时间**。这类漏洞
    不能靠「记得写 until」的自觉，必须由代码兜住。规则：

    - 写了 `until` → 到该日为止；
    - 没写 `until` 但写了 `review_by` → 到 `review_by` 为止（到期自动失效，
      强制复审；结构性缺口用它，而不是用无限期）；
    - 两者都没写 → **只覆盖 `since` 当天**（即单日登记），并打 WARN。

    默认落成单日而不是无限期：漏写字段时宁可让问题重新变红（有人会来看），
    也不能让它静默扩大范围（没人会来看）。
    """
    until = _as_date(gap.get("until")) if gap.get("until") is not None else None
    if gap.get("until") is not None:
        return until  # 显式写了但解析失败 → None 由调用方按「不匹配」处理
    review_by = _as_date(gap.get("review_by")) if gap.get("review_by") is not None else None
    if review_by is not None:
        return review_by
    since = _as_date(gap.get("since")) if gap.get("since") is not None else None
    logger.warning(
        "known gap %s 既无 until 也无 review_by, 按单日 (since=%s) 处理; "
        "结构性缺口请补 review_by, 单次事故请补 until",
        gap.get("id"), since,
    )
    return since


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
    - `kind` **必填**（字符串或列表）：不写就等于匹配该表的所有问题类型，
      这是另一种「一条登记掩盖新事故」，所以缺 kind 的登记项一律不生效；
    - `since` / `until` 为含端点的日期区间；无 `until` 时的行为见
      `gap_effective_until`（不再无限期向后覆盖）；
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
        allowed = set(_as_text_list(kinds))
        if not allowed:
            # kind 必填: 缺省不再视为「不限类型」, 否则一次登记会顺手吞掉
            # 该表日后出现的任何新问题。
            logger.warning("known gap %s 缺 kind 字段, 不参与降级", gap.get("id"))
            continue
        if kind not in allowed:
            continue

        since_raw = gap.get("since")
        if since_raw is not None:
            since = _as_date(since_raw)
            if since is None or day < since:
                continue
        until = gap_effective_until(gap)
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
