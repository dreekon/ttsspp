#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""合并新闻分段并执行 L0-L3 去重。

扫描 news/raw/seg 下全部 JSON，逐条按 published_at 做滚动 24h 过滤。
分析合并类别固定为核心财经（cn_finance/en_finance）；tech_business 保留在
分段文件中，不进入当前 1084 条口径的分析素材。
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()

import argparse
import difflib
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config import setup_logging  # noqa: E402

ROOT_DIR = Path(TSP_HOME + "/scripts/trading")
SEG_DIR = ROOT_DIR / "news" / "raw" / "seg"
OUTPUT_PATH = ROOT_DIR / "news" / "raw" / "analysis_input.json"
LOG_DIR = ROOT_DIR / "logs"

WINDOW_HOURS = 24
MERGE_CATEGORIES = ("cn_finance", "en_finance", "tech_business")
L3_WINDOW_SIZE = 300
L3_SIMILARITY_THRESHOLD = 0.9
L3_NUMBER_RE = re.compile(r"\d+\.?\d*")
L2_DELETE_CHARS = "，。！？、：；“”‘’（）()#【】·%"
L0_HTTP_PREFIXES = ("http://", "https://", "www.")

setup_logging(log_dir=LOG_DIR, log_name="merge_analysis_input.log")
logger = logging.getLogger("merge_analysis_input")


def load_items(path: Path) -> List[Tuple[str, Dict[str, Any]]]:
    """兼容段文件 categorized 结构和旧 raw 顶层分类结构。"""
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:
        logger.warning("Skipped invalid segment %s: %s", path, exc)
        return []

    if isinstance(payload, dict) and isinstance(payload.get("categorized"), dict):
        categories = payload["categorized"]
    elif isinstance(payload, dict):
        categories = payload
    else:
        logger.warning("Skipped unexpected JSON structure: %s", path)
        return []

    tagged = []
    for category in MERGE_CATEGORIES:
        items = categories.get(category)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                tagged.append((category, item))
    return tagged


def parse_published_at(value: Any) -> datetime:
    text = str(value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def is_bad_title(title: str) -> bool:
    cleaned = (title or "").strip().lower()
    return not cleaned or cleaned.startswith(L0_HTTP_PREFIXES)


def normalize_title(title: str) -> str:
    import unicodedata

    normalized = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(
        rf"[{re.escape(L2_DELETE_CHARS)}\s]",
        "",
        normalized,
    )


def number_sequence(title: str) -> List[str]:
    return L3_NUMBER_RE.findall(title)


def is_duplicate_by_similarity(title: str, recent_titles: Iterable[str]) -> bool:
    current_numbers = number_sequence(title)
    for recent_title in recent_titles:
        if number_sequence(recent_title) != current_numbers:
            continue
        ratio = difflib.SequenceMatcher(
            None,
            normalize_title(recent_title),
            normalize_title(title),
        ).ratio()
        if ratio > L3_SIMILARITY_THRESHOLD:
            return True
    return False


def merge_items(now: datetime) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, int]]:
    lower_bound = now - timedelta(hours=WINDOW_HOURS)
    stats = {
        "segments": 0,
        "input_candidates": 0,
        "outside_window": 0,
        "invalid_time": 0,
        "bad_title": 0,
        "duplicate_id": 0,
        "duplicate_title": 0,
        "duplicate_similarity": 0,
        "output": 0,
    }
    source_segments = []
    candidates = []
    seen_ids = set()
    seen_titles = set()
    retained: List[Dict[str, Any]] = []
    retained_by_category: Dict[str, List[Dict[str, Any]]] = {
        category: [] for category in MERGE_CATEGORIES
    }

    segment_paths = sorted(
        (path for path in SEG_DIR.glob("*.json") if path.is_file()),
        key=lambda path: path.name,
    )
    stats["segments"] = len(segment_paths)
    for path in segment_paths:
        loaded = load_items(path)
        source_segments.append(
            {
                "file": path.name,
                "candidate_items": len(loaded),
            }
        )
        for category, item in loaded:
            stats["input_candidates"] += 1
            title = (item.get("title") or "").strip()
            if is_bad_title(title):
                stats["bad_title"] += 1
                continue
            try:
                published_at = parse_published_at(item.get("published_at"))
            except (TypeError, ValueError):
                stats["invalid_time"] += 1
                continue
            if published_at <= lower_bound or published_at > now:
                stats["outside_window"] += 1
                continue
            candidates.append((path.name, category, title, published_at, dict(item)))

    for index, (segment_name, category, title, published_at, item) in enumerate(
        candidates
    ):
        entry_id = item.get("id")
        if entry_id is not None and str(entry_id) in seen_ids:
            stats["duplicate_id"] += 1
            continue

        title_key = normalize_title(title)
        if title_key and title_key in seen_titles:
            stats["duplicate_title"] += 1
            continue

        recent_titles = [
            retained_item["title"]
            for retained_item in retained[-L3_WINDOW_SIZE:]
        ]
        if is_duplicate_by_similarity(title, recent_titles):
            stats["duplicate_similarity"] += 1
            continue

        item["source_segment"] = segment_name
        item["_published_at"] = published_at.isoformat()
        if entry_id is not None:
            seen_ids.add(str(entry_id))
        if title_key:
            seen_titles.add(title_key)
        retained.append(item)
        retained_by_category[category].append(item)
        stats["output"] += 1

    for category in MERGE_CATEGORIES:
        retained_by_category[category].sort(
            key=lambda item: item["_published_at"],
            reverse=True,
        )

    output = {
        "merged_at": now.astimezone().isoformat(),
        "window_start": lower_bound.astimezone().isoformat(),
        "window_end": now.astimezone().isoformat(),
        "source_segments": source_segments,
        "dedup_stats": stats,
        "categorized": retained_by_category,
    }
    return output, stats


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--now",
        help="ISO8601 now override for deterministic historical replay",
    )
    args = parser.parse_args()
    if args.now:
        now = parse_published_at(args.now)
    else:
        now = datetime.now(timezone.utc)
    output, stats = merge_items(now)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as handle:
        json.dump(output, handle, ensure_ascii=False, indent=1)

    logger.info(
        "Merged %s segments: input=%s bad=%s id_dup=%s title_dup=%s sim_dup=%s output=%s -> %s",
        stats["segments"],
        stats["input_candidates"],
        stats["bad_title"],
        stats["duplicate_id"],
        stats["duplicate_title"],
        stats["duplicate_similarity"],
        stats["output"],
        OUTPUT_PATH,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
