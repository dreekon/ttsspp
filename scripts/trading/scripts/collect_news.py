#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
财经新闻采集：从 Miniflux RSS 拉取当日文章，去重→过滤→压缩→分类
输出: ${TSP_HOME}/scripts/trading/news/raw/YYYY-MM-DD.json  (供LLM分析)
      ${TSP_HOME}/scripts/trading/news/raw/YYYY-MM-DD-en.json

过滤逻辑：
- 核心财经源 → 全部保留（cn_finance / en_finance）
- 科技商业源 → 只保留含金融关键词的文章（tech_business）
- 微博关键词源 → 只保留含核心关键词的文章
- 其余全部排除

压缩：摘要从500→120字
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
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from collections import defaultdict

# ── 配置 ──
MINIFLUX_URL = "http://10.10.10.10:8080/v1"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"
NEWS_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/news/raw")
os.makedirs(NEWS_DIR, exist_ok=True)

SUMMARY_MAX = 120  # 摘要最大字数（压缩精简）

# ── 核心财经源（feed_id → 分类）──
# 这些源的文章全部保留，不设关键词过滤
CORE_FINANCE_FEEDS = {
    # 中文财经（26个）
    35: "cn_finance",   # 财联社 - 电报
    36: "cn_finance",   # 财联社 - 热门文章排行榜
    37: "cn_finance",   # 财联社 - 头条
    38: "cn_finance",   # 财经网的微博
    39: "cn_finance",   # 财富中文网
    40: "cn_finance",   # 华尔街见闻
    41: "cn_finance",   # 哈佛商业评论
    42: "cn_finance",   # 商业 - 财富中文网
    44: "cn_finance",   # 吴晓波频道
    45: "cn_finance",   # 华尔街日报
    48: "cn_finance",   # 华尔街见闻 - 资讯 - 最新
    56: "cn_finance",   # 财新网
    57: "cn_finance",   # 界面新闻: 商业
    58: "cn_finance",   # 界面新闻: 财经
    59: "cn_finance",   # 中国日报: 财经
    60: "cn_finance",   # 美股研究社
    61: "cn_finance",   # 第一财经周刊
    62: "cn_finance",   # 福布斯
    64: "cn_finance",   # 21世纪经济报道
    65: "cn_finance",   # 央视财经
    67: "cn_finance",   # 新财富
    68: "cn_finance",   # 经济日报
    94: "cn_finance",   # 今日话题 - 雪球
    95: "cn_finance",   # 数据解读
    98: "cn_finance",   # 数据发布
    # 英文财经（8个）
    100: "en_finance",  # Seeking Alpha
    101: "en_finance",  # Business Line
    102: "en_finance",  # Business News AU
    103: "en_finance",  # Financial Post
    105: "en_finance",  # Fortune
    107: "en_finance",  # CNBC International
    114: "en_finance",  # Ray Dalio
    115: "en_finance",  # CNBC US Top News
    117: "cn_finance",  # 东方财富快讯
    118: "cn_finance",  # 同花顺快讯
    119: "cn_finance",  # 金十快讯
}

# ── 科技商业源（有参考价值，但需关键词过滤）──
TECH_BUSINESS_FEEDS = {
    17,  # 36氪
    25,  # 36氪 - 最新资讯频道
    46,  # MIT 科技评论
    47,  # BMPI
    70,  # 虎嗅
    71,  # 极客公园
    72,  # 钛媒体
    83,  # 品玩
}

# ── 微博关键词源 ──
SOCIAL_FEEDS = {53, 54, 55}  # 原油/美股/黄金关键词

# ── 金融关键词（用于过滤科技/社交源）──
FINANCE_KEYWORDS = [
    "A股", "港股", "美股", "基金", "板块", "涨停", "跌停",
    "行情", "市场", "大盘", "指数", "资金", "主力",
    "原油", "黄金", "期货", "大宗商品",
    "加息", "降息", "降准", "利率", "通胀", "CPI", "PPI",
    "GDP", "PMI", "社融", "信贷", "M2",
    "美联储", "央行", "监管", "政策",
    "IPO", "上市", "退市", "增发", "回购",
    "半导体", "芯片", "AI", "人工智能",
    "新能源", "光伏", "锂电", "储能",
    "消费", "医药", "地产", "银行",
    "北向", "南向", "沪股通", "深股通",
    "华为", "苹果", "特斯拉", "英伟达",
    "贸易", "制裁", "关税", "出口",
    "风险", "机会", "布局", "策略",
    "财报", "业绩", "营收", "利润",
    "估值", "PE", "PB", "ROE",
    "美元", "人民币", "汇率", "外汇",
    "国债", "债券", "收益率",
    "量化", "对冲", "杠杆",
    "牛市", "熊市", "反弹", "回调",
    "长鑫", "寒武纪", "中芯", "茅台",
    "中特估", "央企", "国企",
    "震荡", "分化", "放量", "缩量",
]

# ── 排除的源（噪音）──
EXCLUDED_FEEDS = {
    26,   # 中国新闻网（综合新闻，财经内容已被其他源覆盖）
    43,   # 雷峰网（科技杂谈）
    53,   # 微博-原油（社交，用SOCIAL_FEEDS单独处理）
    54,   # 微博-美股（同上）
    55,   # 微博-黄金（同上）
    63,   # 喷嚏网-财经风云（聚合噪音）
    69,   # cnBeta（科技消费）
    73,   # 驱动之家（科技消费）
    74,   # 超能网（科技消费）
    75,   # 软餐（软件应用）
    76,   # 小众软件
    77,   # 果壳网（科普）
    78,   # 新浪专栏-创事记（科技创业）
    79,   # InfoQ推荐（技术开发）
    80,   # 机核（游戏）
    81,   # 少数派（效率工具）
    82,   # 晚晴幽草轩（个人博客）
    84,   # Readhub - 话题（科技聚合）
    85,   # Readhub - 每日早报
    86,   # Readhub - 区块链
    87,   # Readhub - 科技新闻
    88,   # 奇客Solidot（科技杂谈）
    89,   # 机器之心（AI技术）
    90,   # 新智元（AI技术）
    91,   # 微软研究院AI头条
    92,   # 腾讯科技（AI技术）
    93,   # CSDN（技术开发）
    96,   # 落园（个人博客）
    97,   # 猫笔刀（自媒体）
    99,   # Wei's Blog（个人理财）
    104,  # Financial Samurai（个人理财）
    106,  # HBR IdeaCast（商业播客）
    108,  # Learn To Trade（交易教育）
    109,  # Money Saving Mom（省钱）
    110,  # Money Under 30（个人理财）
    111,  # Nerd's Eye View（理财规划）
    112,  # NerdWallet（个人理财）
    113,  # Oblivious Investor（个人理财）
    116,  # Wise Bread（省钱）
}


def api_get(path, params=None):
    url = f"{MINIFLUX_URL}{path}"
    if params:
        qs = "&".join(f"{k}={v}" for k, v in params.items())
        url = f"{url}?{qs}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": MINIFLUX_TOKEN})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        return json.loads(resp.read())
    except Exception as e:
        print(f"[WARN] API 请求失败: {url} -> {e}", file=sys.stderr)
        return None


def has_finance_keyword(text):
    """检查文本是否包含金融关键词"""
    tl = text.lower()
    return any(kw.lower() in tl for kw in FINANCE_KEYWORDS)


def strip_html(text):
    return re.sub(r'<[^>]+>', '', text).strip()


def get_today_entries():
    """拉取今日文章 → 去重 → 过滤 → 压缩 → 分类"""
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    after_ts = int(today_start.timestamp())
    print(f"拉取今日文章 (after={after_ts})...")

    # 获取feed名称
    feeds_data = api_get("/feeds")
    feed_titles = {}
    if feeds_data:
        for f in feeds_data:
            feed_titles[f["id"]] = f.get("title", "未知")
    total_feeds = len(feeds_data) if feeds_data else 0

    # 分页拉取今日文章
    all_entries = []
    for status in ["unread", "read"]:
        offset = 0
        limit = 200
        while True:
            params = {
                "status": status, "after": str(after_ts),
                "limit": str(limit), "offset": str(offset),
                "direction": "desc",
            }
            data = api_get("/entries", params)
            if not data or not data.get("entries"):
                break
            entries = data["entries"]
            all_entries.extend(entries)
            offset += limit
            print(f"  {status}: 已拉 {len(all_entries)} 篇...", end="\r")
            if len(entries) < limit:
                break
            time.sleep(0.3)

    print(f"\n共拉取 {len(all_entries)} 篇")

    # 去重
    seen = set()
    unique = []
    for e in all_entries:
        h = e.get("hash", "")
        if h and h not in seen:
            seen.add(h)
            unique.append(e)
    print(f"去重后: {len(unique)} 篇")

    # 过滤 → 分类
    categorized = {
        "cn_finance": [],   # 核心中文财经
        "en_finance": [],   # 核心英文财经
        "tech_business": [], # 科技商业（含金融关键词）
    }
    stats = {"core": 0, "tech": 0, "social": 0, "excluded": 0}

    for e in unique:
        feed_id = e.get("feed_id", 0)
        feed_title = feed_titles.get(feed_id, "未知")
        title = e.get("title", "").strip()
        content = strip_html(e.get("content", ""))

        # 排除的源 → 直接跳过
        if feed_id in EXCLUDED_FEEDS:
            stats["excluded"] += 1
            continue

        # 核心财经源 → 全部保留
        if feed_id in CORE_FINANCE_FEEDS:
            cat = CORE_FINANCE_FEEDS[feed_id]
            summary = content[:SUMMARY_MAX] + "..." if len(content) > SUMMARY_MAX else content
            categorized[cat].append({
                "id": e["id"],
                "feed_title": feed_title,
                "title": title,
                "url": e.get("url", ""),
                "published_at": e.get("published_at", ""),
                "summary": summary,
            })
            stats["core"] += 1
            continue

        # 微博关键词源 → 含金融关键词才保留
        if feed_id in SOCIAL_FEEDS:
            if has_finance_keyword(title + " " + content):
                summary = content[:SUMMARY_MAX] + "..." if len(content) > SUMMARY_MAX else content
                categorized["cn_finance"].append({
                    "id": e["id"],
                    "feed_title": feed_title,
                    "title": title,
                    "url": e.get("url", ""),
                    "published_at": e.get("published_at", ""),
                    "summary": summary,
                })
                stats["social"] += 1
            else:
                stats["excluded"] += 1
            continue

        # 科技商业源 → 含金融关键词才保留
        if feed_id in TECH_BUSINESS_FEEDS:
            if has_finance_keyword(title + " " + content):
                summary = content[:SUMMARY_MAX] + "..." if len(content) > SUMMARY_MAX else content
                categorized["tech_business"].append({
                    "id": e["id"],
                    "feed_title": feed_title,
                    "title": title,
                    "url": e.get("url", ""),
                    "published_at": e.get("published_at", ""),
                    "summary": summary,
                })
                stats["tech"] += 1
            else:
                stats["excluded"] += 1
            continue

        # 其他（理论上不会到这里，因为EXCLUDED_FEEDS已覆盖所有非核心源）
        stats["excluded"] += 1

    # 每类按时间排序
    for cat in categorized:
        categorized[cat].sort(key=lambda x: x.get("published_at", ""), reverse=True)

    print(f"\n=== 过滤统计 ===")
    print(f"  核心财经: {stats['core']} 篇")
    print(f"  科技商业(含金融关键词): {stats['tech']} 篇")
    print(f"  微博关键词匹配: {stats['social']} 篇")
    print(f"  排除(噪音): {stats['excluded']} 篇")
    print(f"  最终LLM分析: {stats['core'] + stats['tech'] + stats['social']} 篇")
    for cat, items in categorized.items():
        if items:
            print(f"  {cat}: {len(items)} 篇")

    return categorized, feed_titles


def main():
    print(f"{'='*60}")
    print(f"财经新闻采集 · {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    print(f"{'='*60}")

    categorized, feed_titles = get_today_entries()

    today = datetime.now().strftime("%Y-%m-%d")

    # 写入中文（cn_finance + tech_business）
    cn_data = {
        "cn_finance": categorized["cn_finance"],
        "tech_business": categorized["tech_business"],
    }
    cn_path = os.path.join(NEWS_DIR, f"{today}.json")
    with open(cn_path, "w", encoding="utf-8") as f:
        json.dump(cn_data, f, ensure_ascii=False, indent=2)
    print(f"\n写入: {cn_path} ({os.path.getsize(cn_path)} bytes)")

    # 写入英文
    en_data = {"en_finance": categorized["en_finance"]}
    en_path = os.path.join(NEWS_DIR, f"{today}-en.json")
    with open(en_path, "w", encoding="utf-8") as f:
        json.dump(en_data, f, ensure_ascii=False, indent=2)
    if os.path.getsize(en_path) > 50:
        print(f"写入: {en_path} ({os.path.getsize(en_path)} bytes)")
    else:
        os.remove(en_path)

    print(f"\n✅ 采集完成")


if __name__ == "__main__":
    main()