#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚动 24h 新闻分段采集。

所有时点共用同一窗口语义：after = now - 24h。段内只做 L0-L2 去重，
L3 数字敏感相似度去重留给 merge_analysis_input.py。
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

import json
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from collect_news import (  # noqa: E402
    CORE_FINANCE_FEEDS,
    EXCLUDED_FEEDS,
    FINANCE_KEYWORDS,
    SOCIAL_FEEDS,
    TECH_BUSINESS_FEEDS,
)
from config import setup_logging  # noqa: E402

MINIFLUX_URL = "http://10.10.10.10:8080/v1"
MINIFLUX_TOKEN = (
    "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"
)
NEWS_DIR = Path(TSP_HOME + "/scripts/trading/news/raw")
SEG_DIR = NEWS_DIR / "seg"
LOG_DIR = SCRIPT_DIR.parent / "logs"

SUMMARY_MAX = 600
MINIFLUX_PAGE_LIMIT = 200
L0_HTTP_PREFIXES = ("http://", "https://", "www.")
L2_DELETE_CHARS = "，。！？、：；“”‘’（）()#【】·%"

import logging  # noqa: E402

setup_logging(log_dir=LOG_DIR, log_name="collect_news_seg.log")
logger = logging.getLogger("collect_news_seg")


def api_get(path: str, params=None):
    url = MINIFLUX_URL + path
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={"X-Auth-Token": MINIFLUX_TOKEN},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except Exception as exc:
        logger.warning("Miniflux request failed: %s -> %s", url, exc)
        return None


def strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def has_finance_keyword(text: str) -> bool:
    lowered = text.lower()
    return any(keyword.lower() in lowered for keyword in FINANCE_KEYWORDS)


def is_bad_title(title: str) -> bool:
    cleaned = (title or "").strip().lower()
    return not cleaned or cleaned.startswith(L0_HTTP_PREFIXES)


def normalize_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title or "").lower()
    return re.sub(
        rf"[{re.escape(L2_DELETE_CHARS)}\s]",
        "",
        normalized,
    )


def dedupe_segment_entries(entries, feed_titles):
    stats = {
        "input": len(entries),
        "bad_title": 0,
        "duplicate_id": 0,
        "duplicate_title": 0,
        "source_filtered": 0,
        "output": 0,
    }
    seen_ids = set()
    seen_titles = set()
    categorized = {
        "cn_finance": [],
        "en_finance": [],
        "tech_business": [],
    }

    for entry in entries:
        title = (entry.get("title") or "").strip()
        if is_bad_title(title):
            stats["bad_title"] += 1
            continue

        entry_id = entry.get("id")
        if entry_id is not None and str(entry_id) in seen_ids:
            stats["duplicate_id"] += 1
            continue

        title_key = normalize_title(title)
        if title_key and title_key in seen_titles:
            stats["duplicate_title"] += 1
            continue

        feed_id = entry.get("feed_id", 0)
        content = strip_html(entry.get("content", ""))
        summary = content[:SUMMARY_MAX]
        if len(content) > SUMMARY_MAX:
            summary += "..."

        item = {
            "id": entry.get("id"),
            "hash": entry.get("hash", ""),
            "feed_title": feed_titles.get(feed_id, "未知"),
            "title": title,
            "url": entry.get("url", ""),
            "published_at": entry.get("published_at", ""),
            "summary": summary,
        }

        if feed_id in EXCLUDED_FEEDS:
            stats["source_filtered"] += 1
            continue

        if feed_id in CORE_FINANCE_FEEDS:
            category = CORE_FINANCE_FEEDS[feed_id]
        elif feed_id in SOCIAL_FEEDS:
            if not has_finance_keyword(title + " " + content):
                stats["source_filtered"] += 1
                continue
            category = "cn_finance"
        elif feed_id in TECH_BUSINESS_FEEDS:
            if not has_finance_keyword(title + " " + content):
                stats["source_filtered"] += 1
                continue
            category = "tech_business"
        else:
            stats["source_filtered"] += 1
            continue

        if entry_id is not None:
            seen_ids.add(str(entry_id))
        if title_key:
            seen_titles.add(title_key)
        categorized[category].append(item)
        stats["output"] += 1

    for items in categorized.values():
        items.sort(key=lambda item: item.get("published_at", ""), reverse=True)
    return categorized, stats


def fetch_window_entries(after_ts: int):
    all_entries = []
    for status in ("unread", "read"):
        offset = 0
        while True:
            data = api_get(
                "/entries",
                {
                    "status": status,
                    "after": str(after_ts),
                    "limit": str(MINIFLUX_PAGE_LIMIT),
                    "offset": str(offset),
                    "direction": "desc",
                },
            )
            entries = (data or {}).get("entries") or []
            if not entries:
                break
            all_entries.extend(entries)
            offset += MINIFLUX_PAGE_LIMIT
            logger.info(
                "Fetched %s entries (status=%s)",
                len(all_entries),
                status,
            )
            if len(entries) < MINIFLUX_PAGE_LIMIT:
                break
            time.sleep(0.2)
    return all_entries


def main() -> int:
    now = datetime.now(timezone.utc)
    after = now - timedelta(hours=24)
    after_ts = int(after.timestamp())
    logger.info(
        "Rolling window: %s -> %s",
        after.isoformat(),
        now.isoformat(),
    )

    feeds_data = api_get("/feeds")
    if not feeds_data:
        logger.error("Miniflux feed list unavailable; segment not written")
        return 2
    feed_titles = {
        feed.get("id"): feed.get("title", "未知")
        for feed in feeds_data
        if feed.get("id") is not None
    }
    entries = fetch_window_entries(after_ts)
    if not entries:
        logger.error("Miniflux returned no entries; segment not written")
        return 2
    categorized, stats = dedupe_segment_entries(entries, feed_titles)

    segment = {
        "window_start": after.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_end": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "categorized": categorized,
        "dedup_stats": stats,
    }

    SEG_DIR.mkdir(parents=True, exist_ok=True)
    output_name = datetime.now().strftime("%Y-%m-%d_%H%M") + ".json"
    output_path = SEG_DIR / output_name
    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(segment, handle, ensure_ascii=False, indent=1)

    logger.info(
        "Segment saved: %s (%s entries; input=%s bad=%s id_dup=%s title_dup=%s filtered=%s)",
        output_path,
        stats["output"],
        stats["input"],
        stats["bad_title"],
        stats["duplicate_id"],
        stats["duplicate_title"],
        stats["source_filtered"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
