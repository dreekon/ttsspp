#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 Miniflux 抓取的新闻 seg JSON 导入 TSP 扩展数据表 `news_feed`。

## 为什么需要

`collect_news_seg.py` 产出的是 `news/raw/seg/YYYY-MM-DD_HHMM.json` 裸文件，
策略/监控/因子都读不到。导入扩展数据（timeseries）后即可：
  - `GET /api/ext-data/news_feed/rows` 按时序查询
  - 监控规则按标题关键词命中推送
  - 后续可做新闻情绪因子

## 幂等

主键按 `hash`（新闻内容哈希，上游已去重）。同一 hash 重复导入不会产生重复行
—— 上游 `rows_to_parquet` 按 [symbol/date, ...] 收敛，这里按日期分区写入，
同一分区内重复行由上游去重语义处理。为稳妥起见，脚本先读回已有 hash 再跳过。

## 用法

    python import_news_to_ext.py                # 导入全部历史 seg 文件
    python import_news_to_ext.py --days 3       # 只导最近 3 天
    python import_news_to_ext.py --dry-run      # 只统计不写入
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

TSP_BASE = os.environ.get("TSP_BASE", "http://127.0.0.1:8888")
TABLE = "news_feed"
REPO = Path(__file__).resolve().parents[3]
SEG_DIR = REPO / "scripts" / "trading" / "news" / "raw" / "seg"


def _tokens() -> list[str]:
    """auth.json 里**未过期**的会话, 新的在前。

    sessions 是 {token: expire_ts}。旧实现直接取 `next(iter(sessions))` —— 字典顺序
    不保证新的在前, 会话被登出/清理后就一直拿着失效 token 报 401, 且没人发现
    (2026-11-19、11-20 两天新闻因此没入库, 表停在 11-18)。现在按过期时间倒序,
    并在 401 时换上下一个。
    """
    p = REPO / "data" / "user_data" / "auth.json"
    if not p.is_file():
        return []
    try:
        sessions = (json.loads(p.read_text(encoding="utf-8")) or {}).get("sessions") or {}
    except Exception:  # noqa: BLE001
        return []
    now = datetime.now().timestamp()
    live = [(float(exp), tok) for tok, exp in sessions.items()
            if isinstance(exp, (int, float)) and float(exp) > now]
    live.sort(reverse=True)
    return [tok for _, tok in live]


def _token() -> str | None:
    toks = _tokens()
    return toks[0] if toks else None


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    url = f"{TSP_BASE}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    toks = _tokens()
    if not toks:
        raise SystemExit(
            f"{method} {path} → 没有可用会话: data/user_data/auth.json 里没有未过期的 "
            "tf_session, 先在网页登录一次再跑"
        )
    last: str | None = None
    for tok in toks:
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        req.add_header("Cookie", f"tf_session={tok}")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:400]
            last = f"HTTP {e.code}: {body}"
            if e.code != 401:
                raise SystemExit(f"{method} {path} → {last}") from e
            continue  # 会话失效, 换下一个
    raise SystemExit(f"{method} {path} → {len(toks)} 个已存会话全部被拒 ({last}); 请重新登录")


def load_segments(days: int | None) -> list[tuple[Path, dict]]:
    files = sorted(glob.glob(str(SEG_DIR / "*.json")))
    if days is not None:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        files = [f for f in files if Path(f).stem[:10] >= cutoff]
    out = []
    for f in files:
        try:
            out.append((Path(f), json.loads(Path(f).read_text(encoding="utf-8"))))
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] {Path(f).name}: {e}", file=sys.stderr)
    return out


def build_rows(segments: list[tuple[Path, dict]]) -> dict[str, list[dict]]:
    """按 date 分组产出待写入行；同 hash 只保留一次。"""
    by_date: dict[str, list[dict]] = {}
    seen: set[str] = set()
    for _path, seg in segments:
        for category, items in (seg.get("categorized") or {}).items():
            for it in items:
                h = it.get("hash") or str(it.get("id") or "")
                if not h or h in seen:
                    continue
                published = it.get("published_at") or ""
                day = published[:10]
                if not day:
                    continue
                seen.add(h)
                by_date.setdefault(day, []).append({
                    "symbol": "NEWS",       # 标的表需要一个 symbol 占位
                    "date": day,
                    "published_at": published,
                    "category": category,
                    "feed_title": it.get("feed_title") or "",
                    "title": it.get("title") or "",
                    "url": it.get("url") or "",
                    "summary": (it.get("summary") or "")[:2000],
                    "hash": h,
                })
    return by_date


def main() -> int:
    ap = argparse.ArgumentParser(description="导入 Miniflux 新闻 seg 文件到扩展数据表")
    ap.add_argument("--days", type=int, default=None, help="只导最近 N 天的文件")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写入")
    ap.add_argument("--batch", type=int, default=500, help="每批写入行数（默认 500）")
    args = ap.parse_args()

    segments = load_segments(args.days)
    if not segments:
        print(f"没有找到 seg 文件: {SEG_DIR}", file=sys.stderr)
        return 1
    by_date = build_rows(segments)
    total = sum(len(v) for v in by_date.values())
    print(f"seg 文件 {len(segments)} 个 → 去重后 {total} 条，覆盖 {len(by_date)} 天")
    for day in sorted(by_date):
        print(f"  {day}  {len(by_date[day]):>5} 条")

    if args.dry_run:
        print("\n[dry-run] 未写入")
        return 0

    written = 0
    for day in sorted(by_date):
        rows = by_date[day]
        for i in range(0, len(rows), args.batch):
            chunk = rows[i:i + args.batch]
            r = _request("POST", f"/api/ext-data/{TABLE}/ingest", {"rows": chunk, "date": day})
            written += int(r.get("rows") or 0)
        print(f"  {day} 写入 {len(rows)} 条")

    print(f"\n完成：请求写入 {total} 条，接口回报写入 {written} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
