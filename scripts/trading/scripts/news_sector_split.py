#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 analysis_input.json 中的新闻按行业拆分 —— AxData 版。

2026-11-22 改版：数据源从 LGDB 切到 AxData + 本地维表。原版依赖
`lgdb_reader` 的 `vals(TABLE_SECTOR, date)` 与 `vals_prefix(STOCK_TABLE)`，
而 LGDB 读服务已不可达（Connection refused），该脚本每天 3 次（08:30/14:10/18:30）
把 `news_analysis_input.sh` 打成 FAIL=1。

数据源替换：
- 行业 → 成分股：本地 ext 表 `data/ext_data/ext_hy_ths/part.parquet`
  （列 `所属同花顺行业` 形如 `非银金融-证券-证券Ⅲ`，取首段即同花顺一级行业，91 个）
- 股票代码 → 名称：同一张表的 `股票简称` / `code` 列

**为什么不用 AxData `sector_member`**：2026-11-22 实测该表 93,514 行 / 1,337 个
板块（concept 978 + 申万 sw_1 28 / sw_2 104 / sw_3 227），其中概念绝大多数是宽泛
标签——「融资融券」3,835 个成员、「深股通」1,866、「沪股通」1,636（全表成员仅
5,647 个，即融资融券覆盖 68% 市场）。用它们做匹配，一条新闻会同时命中几十个板块，
输出从 24 个键膨胀到 869 个、文件 172KB → 14.9MB，strong 桶被稀释到失去意义。
同花顺一级行业（91 个）才是原版「同花顺 90 行业」口径的真源。

匹配规则与原版保持一致（三段）：
- strong / canonical_title        行业名直接出现在新闻标题
- strong / constituent_stock      成分股名出现在新闻摘要
- weak   / supplement_title_keyword CLI 里声明的补充关键词命中标题

原版还从 LGDB「板块」表读申万二级/概念名作补充标题词。注意：`sector_member`
**确实有**申万二级(104)/三级(227) 与概念(978)，但用的是**申万**体系，而本地
ext 与新闻打分口径是**同花顺**体系——两套名称交集仅 7/91，混用会串味；且该表
**无日期列**（纯成员快照，拿不到历史成分）。因此**补充词只保留行业名本身**：
weak 桶会因此变少，事实性的 strong 命中不受影响。这是口径差异，不是回归。
"""
from __future__ import annotations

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
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config import setup_logging  # noqa: E402

ROOT_DIR = Path(TSP_HOME + "/scripts/trading")
INPUT_PATH = ROOT_DIR / "news" / "raw" / "analysis_input.json"
OUTPUT_PATH = ROOT_DIR / "news" / "raw" / "sector_news.json"
LOG_DIR = ROOT_DIR / "logs"

#: 同花顺行业归属表（ext 表 ext_hy_ths 发布产物）。
#: 列：股票代码 / 股票简称 / 所属同花顺行业（`一级-二级[-三级]`）/ symbol / code
EXT_INDUSTRY_PARQUET = Path(TSP_HOME) / "data" / "ext_data" / "ext_hy_ths" / "part.parquet"

#: 纯行情播报词：标题里同时出现数字 + 这些词时，该条不是行业新闻而是行情播报。
#: 与原版一致——行情播报会命中大量行业名（「银行板块涨超 2%」），不滤会淹没真实题材。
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


def load_industry_frame():
    """读同花顺行业归属表。返回 (frame, code->name, 一级行业名列表)。"""
    try:
        import polars as pl
    except ImportError:
        logger.warning("polars 不可用，无法读取 %s", EXT_INDUSTRY_PARQUET)
        return None, {}, []
    try:
        frame = pl.read_parquet(EXT_INDUSTRY_PARQUET)
    except Exception as exc:  # noqa: BLE001
        logger.warning("同花顺行业表读取失败: %s", exc)
        return None, {}, []

    stock_names: Dict[str, str] = {}
    for code, name in zip(frame["code"].to_list(), frame["股票简称"].to_list()):
        code_s, name_s = str(code or "").strip(), str(name or "").strip()
        if re.fullmatch(r"\d{6}", code_s) and len(name_s) >= 2:
            stock_names[code_s] = name_s
    logger.info("股票名称映射: %s 条", len(stock_names))
    return frame, stock_names, []


def load_industries(frame, stock_names: Dict[str, str]) -> Dict[str, Set[str]]:
    """一级行业名 -> 成分股名集合。

    `所属同花顺行业` 是分层字符串（如 `非银金融-证券-证券Ⅲ`），首段即一级行业。
    同一只股票只归属一个一级行业，所以按一级行业聚合天然互斥。
    """
    if frame is None:
        return {}
    industries: Dict[str, Set[str]] = {}
    try:
        lv1 = frame["所属同花顺行业"].str.split("-").list.first()
        names = frame["股票简称"].to_list()
    except Exception as exc:  # noqa: BLE001
        logger.warning("行业列解析失败: %s", exc)
        return {}
    for industry, name in zip(lv1.to_list(), names):
        industry_s = str(industry or "").strip()
        name_s = str(name or "").strip()
        if not industry_s or len(name_s) < 2:
            continue
        industries.setdefault(industry_s, set()).add(name_s)
    logger.info("一级行业映射: %s 个行业, %s 个成分股名",
                len(industries), sum(len(v) for v in industries.values()))
    return industries


def build_industry_terms(industries: Dict[str, Set[str]]) -> Dict[str, Dict[str, Set[str]]]:
    """行业名 -> {title_terms, stock_names}。

    补充标题词只有行业名本身（AxData 无申万二级/概念分类体系，见模块 docstring）。
    """
    return {
        name: {"title_terms": {name}, "stock_names": set(members)}
        for name, members in industries.items()
        if name
    }


def is_pure_market_title(title: str) -> bool:
    return bool(re.search(r"\d", title)) and any(word in title for word in PURE_MARKET_WORDS)


def split_sectors() -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    try:
        with INPUT_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception as exc:  # noqa: BLE001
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

    frame, stock_names, _ = load_industry_frame()
    industries = load_industries(frame, stock_names)
    industry_terms = build_industry_terms(industries)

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
            canonical_hit = bool(title) and industry_name in title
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
        "Sector split: industries=%s input=%s pure_market=%s matched_items=%s strong=%s weak=%s",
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
