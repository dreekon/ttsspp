#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
miniflux_search.py — Miniflux RSS 本地检索工具（中文友好版）

背景：Miniflux 的 /v1/entries?search= 用 PG 全文检索，中文长词/组合词
（如"退市新规"、"LOF退市"）分词失败返回 0 条，但内容实际存在。
绕过：用 search 接口搜英文词/2字短词（LOF/QDII/退市/新规），
再按 created_at（抓取时间，本机时区正确）过滤窗口。

用法：
  python3 miniflux_search.py "关键词1" "关键词2" ... [--days 30] [--json]
示例：
  python3 miniflux_search.py "退市" "新规" "LOF"
  python3 miniflux_search.py "全球芯片" --days 7

输出：命中条目（标题/时间/来源/链接），无命中时 exit code 1（供上层 miss→web_search 判断）
"""
import argparse
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

MINIFLUX_URL = "http://10.10.10.10:8080/v1"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"


def api_get(path, params=None):
    url = f"{MINIFLUX_URL}{path}"
    if params:
        qs = "&".join(f"{k}={urllib.parse.quote(str(v))}" for k, v in params.items())
        url = f"{url}?{qs}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": MINIFLUX_TOKEN})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search_keyword(keyword, limit=100):
    """用 Miniflux search 接口搜单个关键词。
    注意：中文长词/组合词（如"退市新规"）分词失败返回 0 条，
    但英文词和 2 字短词可靠（如 LOF/QDII/退市/新规）。
    """
    return api_get("/entries", {"search": keyword, "limit": limit}).get("entries", [])


def main():
    parser = argparse.ArgumentParser(description="Miniflux RSS 中文检索")
    parser.add_argument("keywords", nargs="+", help="搜索关键词（多个为或关系）")
    parser.add_argument("--days", type=int, default=30, help="回溯天数(默认30,按created_at过滤)")
    parser.add_argument("--json", action="store_true", help="输出JSON")
    args = parser.parse_args()

    cutoff = (datetime.now() - timedelta(days=args.days)).strftime("%Y-%m-%d")
    seen = {}
    for kw in args.keywords:
        try:
            entries = search_keyword(kw)
        except Exception as e:
            print(f"⚠️ 搜索[{kw}]失败: {e}", file=sys.stderr)
            continue
        for e in entries:
            created = (e.get("created_at") or "")[:10]
            if created < cutoff:
                continue
            seen[e.get("id")] = e

    hits = []
    for e in seen.values():
        title = e.get("title") or ""
        if any(k in title or k in (e.get("content") or "") for k in args.keywords):
            hits.append({
                "title": title[:120],
                "created": (e.get("created_at") or "")[:16],
                "published": (e.get("published_at") or "")[:16],
                "feed": (e.get("feed", {}) or {}).get("title", ""),
                "url": e.get("url", ""),
            })
    hits.sort(key=lambda x: x["created"], reverse=True)

    if args.json:
        print(json.dumps(hits, ensure_ascii=False, indent=1))
    else:
        if not hits:
            print(f"❌ 近{args.days}天无命中: {' / '.join(args.keywords)}")
        else:
            print(f"✅ 命中 {len(hits)} 条（近{args.days}天）:")
            for h in hits[:30]:
                print(f"  {h['created']} [{h['feed']}] {h['title']}")
                print(f"    {h['url']}")

    sys.exit(0 if hits else 1)


if __name__ == "__main__":
    main()
