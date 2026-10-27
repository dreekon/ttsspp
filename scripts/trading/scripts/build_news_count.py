#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 news_feed 扩展表聚合「每日每股新闻热度」，写入 news_count 表。

## 为什么需要

`news_feed` 是新闻原文（每行一条新闻），策略无法直接消费。
本脚本按「股票名称在新闻文本中的出现次数」聚合出 (symbol, date, count)，
策略即可把「该股今日被提到多少次」当因子用。

## 匹配口径（重要）

用维表全称做**精确子串匹配**，宁可漏报不要误报。三条约束：

1. **长度 ≥ 4 才参与匹配**：3 字名里 767 个虽有专有名词（片仔癀），
   但也混着「机器人」「太阳能」这类通用词 —— 实测「机器人」66 条命中里
   几乎全指行业概念而非 300024.SZ，误报率极高。4 字起误报显著下降。
2. **通用词黑名单**：即使 ≥4 字，仍有「东方财富」「中国平安」这类既是公司名
   又是常用表达的，单独列出禁用（见 GENERIC_NAMES）。
3. **重名标的不参与**：维表里 16 个名称对应多个 symbol（如「百联股份」），
   无法判定指向哪只，直接跳过而不是猜测。

## 幂等

按 (symbol, date) 聚合后整日覆盖写入，重复运行结果一致。

## 用法

    python build_news_count.py                # 全量回填
    python build_news_count.py --days 7       # 只处理最近 7 天
    python build_news_count.py --dry-run      # 只统计不写入
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

TSP_BASE = os.environ.get("TSP_BASE", "http://127.0.0.1:8888")
SRC_TABLE = "news_feed"
DST_TABLE = "news_count"
REPO = Path(__file__).resolve().parents[3]

# 参与匹配的最小名称长度。3 字名误报率高（「机器人」「太阳能」），4 字起才用。
MIN_NAME_LEN = 4

# 通用词黑名单：既是股票名，又是日常/行业常用表达，子串匹配必然误报。
GENERIC_NAMES = {
    "机器人", "太阳能", "中国平安", "平安银行", "东方财富", "中国石化", "中国石油",
    "中国银行", "工商银行", "建设银行", "农业银行", "招商银行", "交通银行",
    "中国联通", "中国移动", "中国电信", "中国建筑", "中国铁建", "中国中铁",
    "人工智能", "新能源汽车", "半导体", "光伏", "锂电池",
}


def _token() -> str | None:
    p = REPO / "data" / "user_data" / "auth.json"
    if p.is_file():
        try:
            sessions = (json.loads(p.read_text(encoding="utf-8")) or {}).get("sessions") or {}
            if sessions:
                return next(iter(sessions))
        except Exception:  # noqa: BLE001
            pass
    return None


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"{TSP_BASE}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    tok = _token()
    if tok:
        req.add_header("Cookie", f"tf_session={tok}")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()[:400]
        raise SystemExit(f"{method} {path} → HTTP {e.code}: {body}") from e


def load_name_map() -> dict[str, str]:
    """维表 → {名称: symbol}。排除短名、黑名单、重名。"""
    import polars as pl

    raw: dict[str, list[str]] = {}
    for t in ("instruments", "instruments_etf"):
        p = REPO / "data" / t / f"{t}.parquet"
        if not p.is_file():
            continue
        df = pl.read_parquet(p)
        if "name" not in df.columns or "symbol" not in df.columns:
            continue
        for r in df.select(["symbol", "name"]).to_dicts():
            n = (r["name"] or "").strip()
            if len(n) < MIN_NAME_LEN or n in GENERIC_NAMES:
                continue
            raw.setdefault(n, []).append(r["symbol"])
    # 重名丢弃（无法判定指向）
    out = {n: syms[0] for n, syms in raw.items() if len(syms) == 1}
    return out


def fetch_news(days: int | None) -> dict[str, list[dict]]:
    """按日拉 news_feed 全量行，返回 {date: rows}。"""
    # 先取日期分区清单
    dates: list[str] = []
    ts_dir = REPO / "data" / "ext_data" / SRC_TABLE / "timeseries"
    if ts_dir.is_dir():
        for d in sorted(ts_dir.iterdir()):
            if d.name.startswith("date="):
                dates.append(d.name[5:])
    if days is not None:
        dates = dates[-days:]
    out: dict[str, list[dict]] = {}
    for day in dates:
        rows: list[dict] = []
        offset = 0
        while True:
            r = _request("GET", f"/api/ext-data/{SRC_TABLE}/rows"
                                f"?start_date={day}&end_date={day}&limit=2000&offset={offset}")
            batch = r.get("rows") or []
            rows.extend(batch)
            offset += len(batch)
            if len(batch) < 2000 or offset >= int(r.get("total") or 0):
                break
        if rows:
            out[day] = rows
    return out


def build_counts(news_by_date: dict[str, list[dict]], name_map: dict[str, str]) -> dict[str, list[dict]]:
    """{date: rows} → {date: [{symbol, date, count}]}"""
    out: dict[str, list[dict]] = {}
    for day, rows in news_by_date.items():
        cnt: dict[str, int] = {}
        for row in rows:
            text = (row.get("title") or "") + " " + (row.get("summary") or "")
            if not text.strip():
                continue
            for name, sym in name_map.items():
                if name in text:
                    cnt[sym] = cnt.get(sym, 0) + 1
        if cnt:
            out[day] = [
                {"symbol": s, "date": day, "count": c}
                for s, c in sorted(cnt.items(), key=lambda x: -x[1])
            ]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="聚合每日每股新闻热度到 news_count 扩展表")
    ap.add_argument("--days", type=int, default=None, help="只处理最近 N 天")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写入")
    ap.add_argument("--batch", type=int, default=800, help="每批写入行数")
    args = ap.parse_args()

    name_map = load_name_map()
    print(f"可用名称: {len(name_map)} 个（长度>={MIN_NAME_LEN}，已排除黑名单与重名）")

    news = fetch_news(args.days)
    print(f"读到 {len(news)} 天的新闻，共 {sum(len(v) for v in news.values())} 条")

    counts = build_counts(news, name_map)
    total = sum(len(v) for v in counts.values())
    print(f"聚合出 {total} 行（{len(counts)} 天）")
    for day in sorted(counts)[-5:]:
        top = counts[day][:3]
        inv = {v: k for k, v in name_map.items()}
        desc = ", ".join(f"{inv.get(r['symbol'],'?')}×{r['count']}" for r in top)
        print(f"  {day}  {len(counts[day]):>4} 只  热度前三: {desc}")

    if args.dry_run:
        print("\n[dry-run] 未写入")
        return 0

    written = 0
    for day in sorted(counts):
        rows = counts[day]
        for i in range(0, len(rows), args.batch):
            chunk = rows[i:i + args.batch]
            r = _request("POST", f"/api/ext-data/{DST_TABLE}/ingest",
                         {"rows": chunk, "date": day})
            written += int(r.get("rows") or 0)
    print(f"\n完成：写入 {written} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
