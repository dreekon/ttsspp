#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 analysis_input.json 中的新闻按当日行业拆分。

行业输出键来自 LGDB 每日板块（同花顺 90 行业）。LGDB 板块表的
申万二级/概念名作为补充标题词，仅当能通过板块代码或名称映射回
90 行业时使用。成分股名通过股票代码表映射。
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
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config import setup_logging  # noqa: E402
from lgdb_reader import (  # noqa: E402
    TABLE_SECTOR,
    fetch_recent_dates,
    get_client,
    vals,
)

ROOT_DIR = Path(TSP_HOME + "/scripts/trading")
INPUT_PATH = ROOT_DIR / "news" / "raw" / "analysis_input.json"
OUTPUT_PATH = ROOT_DIR / "news" / "raw" / "sector_news.json"
LOG_DIR = ROOT_DIR / "logs"

BOARD_TABLE = "板块"
STOCK_TABLE = "股票代码"
SUPPLEMENT_CATEGORIES = {"申万二级", "概念"}
PURE_MARKET_WORDS = (
    "站上",
    "跌破",
    "涨超",
    "跌超",
    "报价",
    "现报",
    "报收",
    "成交额",
    "成交破",
)

setup_logging(log_dir=LOG_DIR, log_name="news_sector_split.log")
logger = logging.getLogger("news_sector_split")


def iter_dict_rows(data: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(data, dict):
        if any(isinstance(value, dict) for value in data.values()):
            for value in data.values():
                yield from iter_dict_rows(value)
        else:
            yield data
    elif isinstance(data, list):
        for value in data:
            yield from iter_dict_rows(value)


def latest_sector_date() -> str:
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    dates = fetch_recent_dates(TABLE_SECTOR, "%Y-%m-%d", limit=1)
    return dates[0] if dates else today


def load_daily_industries() -> Tuple[str, List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    sector_date = latest_sector_date()
    raw_rows = vals(TABLE_SECTOR, sector_date)
    rows = [row for row in iter_dict_rows(raw_rows) if row.get("sector_name")]
    by_name = {
        str(row["sector_name"]).strip(): row
        for row in rows
        if str(row.get("sector_name") or "").strip()
    }
    if not by_name:
        logger.error("LGDB 每日板块无行业数据: date=%s", sector_date)
    return sector_date, rows, by_name


def board_code(value: Any) -> str:
    return str(value or "").strip().removesuffix(".SL")


def normalize_board_symbols(value: Any, stock_names: Dict[str, str]) -> List[str]:
    names: Set[str] = set()
    if value is None:
        return []
    values = value if isinstance(value, list) else [value]
    for item in values:
        if isinstance(item, dict):
            code = str(item.get("code") or item.get("symbol") or "")
            name = str(item.get("name") or "")
        else:
            text = str(item).strip()
            match = re.match(r"^(\d{6})\s*[-_/ ]?\s*(.*)$", text)
            code = match.group(1) if match else ""
            name = match.group(2).strip() if match else text
        if code:
            mapped_name = stock_names.get(code)
            if mapped_name and len(mapped_name) >= 2:
                names.add(mapped_name)
        if name and len(name) >= 2 and not name.startswith("http"):
            names.add(name)
    return sorted(names)


def load_stock_names() -> Dict[str, str]:
    client = get_client()
    names: Dict[str, str] = {}
    try:
        raw_rows = get_client().vals_prefix(STOCK_TABLE)
    except Exception as exc:
        logger.warning("LGDB 股票代码读取失败: %s", exc)
        return names

    for row in iter_dict_rows(raw_rows):
        code = str(row.get("code") or "").strip()
        name = str(row.get("name") or "").strip()
        if re.fullmatch(r"\d{6}", code) and len(name) >= 2:
            names[code] = name
    logger.info("LGDB 股票代码名称映射: %s 条", len(names))
    return names


def build_industry_terms(
    daily_rows: List[Dict[str, Any]],
    daily_by_name: Dict[str, Dict[str, Any]],
    stock_names: Dict[str, str],
) -> Dict[str, Dict[str, Set[str]]]:
    """构造 90 行业 -> {title_terms, stock_names}。"""
    terms: Dict[str, Dict[str, Set[str]]] = {
        str(row.get("sector_name")).strip(): {
            "title_terms": {str(row.get("sector_name")).strip()},
            "stock_names": set(),
        }
        for row in daily_rows
        if str(row.get("sector_name") or "").strip()
    }
    by_code = {
        board_code(row.get("sector_code")): row
        for row in daily_rows
        if board_code(row.get("sector_code"))
    }

    try:
        board_rows = list(iter_dict_rows(get_client().vals_prefix(BOARD_TABLE)))
        logger.info("LGDB 板块读取: %s 行", len(board_rows))
    except Exception as exc:
        logger.warning("LGDB 板块读取失败: %s", exc)
        board_rows = []

    for row in board_rows:
        name = str(row.get("name") or "").strip()
        if not name or str(row.get("category") or "").strip() not in SUPPLEMENT_CATEGORIES:
            continue
        primary_name = ""
        primary = by_code.get(board_code(row.get("code")))
        if primary is not None:
            primary_name = str(primary.get("sector_name") or "").strip()
        if not primary_name:
            # 命名重叠时才归并，避免一个概念名凭空新增为输出行业。
            for industry_name in daily_by_name:
                if industry_name and (industry_name in name or name in industry_name):
                    primary_name = industry_name
                    break
        if not primary_name or primary_name not in terms:
            continue

        terms[primary_name]["title_terms"].add(name)
        for stock_name in normalize_board_symbols(row.get("symbols"), stock_names):
            terms[primary_name]["stock_names"].add(stock_name)
    return terms


def is_pure_market_title(title: str) -> bool:
    return bool(re.search(r"\d", title)) and any(
        word in title for word in PURE_MARKET_WORDS
    )


def split_sectors() -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    try:
        with INPUT_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:
        logger.error("analysis_input.json 读取失败: %s", exc)
        raise

    categories = payload.get("categorized") if isinstance(payload, dict) else None
    items: List[Dict[str, Any]] = []
    if isinstance(categories, dict):
        for category in ("cn_finance", "en_finance"):
            category_items = categories.get(category)
            if isinstance(category_items, list):
                items.extend(item for item in category_items if isinstance(item, dict))
    if not items:
        logger.error("analysis_input.json 无 cn/en 新闻条目")

    sector_date, daily_rows, daily_by_name = load_daily_industries()
    stock_names = load_stock_names()
    industry_terms = build_industry_terms(daily_rows, daily_by_name, stock_names)

    result: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    stats = {
        "input": len(items),
        "pure_market_filtered": 0,
        "matched": 0,
        "strong": 0,
        "weak": 0,
    }
    for item in items:
        title = str(item.get("title") or "").strip()
        summary = str(item.get("summary") or "")
        if is_pure_market_title(title):
            stats["pure_market_filtered"] += 1
            continue

        matched_any = False
        for industry_name, words in industry_terms.items():
            canonical_hit = title and industry_name in title
            stock_hit = any(
                stock_name and stock_name in summary
                for stock_name in words["stock_names"]
            )
            keyword_hit = any(
                keyword and keyword in title
                for keyword in words["title_terms"]
            )

            bucket = None
            match_reason = ""
            if canonical_hit or stock_hit:
                bucket = "strong"
                match_reason = "canonical_title" if canonical_hit else "constituent_stock"
            elif keyword_hit:
                bucket = "weak"
                match_reason = "supplement_title_keyword"
            if bucket is None:
                continue

            matched_item = dict(item)
            matched_item["match_type"] = bucket
            matched_item["match_reason"] = match_reason
            result.setdefault(industry_name, {"strong": [], "weak": []})
            result[industry_name][bucket].append(matched_item)
            matched_any = True
            stats[bucket] += 1

        if matched_any:
            stats["matched"] += 1

    logger.info(
        "Sector split: date=%s industries=%s input=%s pure_market=%s matched_items=%s strong=%s weak=%s",
        sector_date,
        len(result),
        stats["input"],
        stats["pure_market_filtered"],
        stats["matched"],
        stats["strong"],
        stats["weak"],
    )
    return result


def main() -> int:
    result = split_sectors()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=1)
    logger.info("Sector news saved: %s", OUTPUT_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
