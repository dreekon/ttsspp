#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
增量新闻拉取：昨日16:00 → 现在 的新增数据（供 8:30 每日财经+机会分析 cron 用）

背景：collect_news.py 每天 16:00 采集当日全量 raw（覆盖前日16:00→当日16:00）。
8:30 任务需要的是「昨日16:00 → 今晨8:30」窗口内的增量新闻，避免重读昨日 raw 全文。

用法：
    python3 fetch_incremental_news.py            # 默认窗口=昨日16:00→现在，输出增量 JSON
    python3 fetch_incremental_news.py --hours 8  # 自定义窗口=8小时前→现在

输出：${TSP_HOME}/scripts/trading/news/raw/incremental_latest.json（LLM 分析的增量数据）
      stdout 打印摘要（条数/分类/样例标题）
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
import json, sys, time, urllib.request, urllib.parse, re, os, glob
from datetime import datetime, timezone, timedelta

MINIFLUX_URL = "http://10.10.10.10:8080/v1"
MINIFLUX_TOKEN = "dd91786b6d480b9184a320aa6e03be9ec92822269f834b489d6863f3cd28caea"

# 豆包分析报告目录（作为新闻补充源）
DOUYIN_ANALYSES_DIR = os.path.expanduser("~/projects/douyin-doubao-analyzer/douyin-analyses")
# 有交易机会的判定词：命中任一 → 该报告作为新闻源
TRADE_OPPORTUNITY_KEYWORDS = [
    "机会", "标的", "板块", "ETF", "买入", "关注", "催化", "选股", "龙头",
    "持仓", "布局", "主线", "涨停", "连阳", "异动", "套利", "溢价", "配置",
    "主线赛道", "受益", "弹性", "补涨", "右侧", "趋势", "信号", "目标",
]

# 核心财经源（与 collect_news.py 同口径）
CORE_FINANCE_FEEDS = {
    35: "cn_finance", 36: "cn_finance", 37: "cn_finance", 38: "cn_finance",
    39: "cn_finance", 40: "cn_finance", 41: "cn_finance", 42: "cn_finance",
    44: "cn_finance", 45: "cn_finance", 48: "cn_finance", 56: "cn_finance",
    57: "cn_finance", 58: "cn_finance", 59: "cn_finance", 60: "cn_finance",
    61: "cn_finance", 62: "cn_finance", 64: "cn_finance",
}
# 微博关键词源 / 科技商业源 ID（与 collect_news.py 一致时按需补充，此处核心用 CORE 即可）
EXCLUDED_FEEDS = {26, 43, 53, 54, 55, 63, 69, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 96, 97, 99, 104, 106, 108, 109, 110, 111, 112, 113, 116}
SUMMARY_MAX = 600

FINANCE_KEYWORDS = [
    "股票", "股市", "A股", "港股", "美股", "ETF", "基金", "板块", "大盘",
    "原油", "黄金", "期货", "大宗商品", "加息", "降息", "降准", "利率", "通胀", "CPI", "PPI",
    "GDP", "PMI", "社融", "信贷", "M2", "美联储", "央行", "监管", "政策",
    "IPO", "上市", "退市", "增发", "回购", "半导体", "芯片", "AI", "人工智能",
    "新能源", "光伏", "锂电", "储能", "消费", "医药", "地产", "银行",
    "北向", "南向", "沪股通", "深股通", "华为", "苹果", "特斯拉", "英伟达",
    "贸易", "制裁", "关税", "出口", "风险", "机会", "布局", "策略",
    "财报", "业绩", "营收", "利润", "估值", "PE", "PB", "ROE",
    "美元", "人民币", "汇率", "外汇", "国债", "债券", "收益率",
    "量化", "对冲", "杠杆", "牛市", "熊市", "反弹", "回调",
    "长鑫", "寒武纪", "中芯", "茅台", "中特估", "央企", "国企", "震荡", "分化", "放量", "缩量",
]


def api_get(path, params=None):
    url = f"{MINIFLUX_URL}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": MINIFLUX_TOKEN})
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        return json.loads(resp.read())
    except Exception as e:
        print(f"[WARN] API 请求失败: {url} -> {e}", file=sys.stderr)
        return None


def strip_html(text):
    return re.sub(r'<[^>]+>', '', text or '').strip()


def has_finance_keyword(text):
    tl = text.lower()
    return any(kw.lower() in tl for kw in FINANCE_KEYWORDS)


def get_douyin_reports(after_ts_ms):
    """收集豆包分析报告（窗口内新增 + 有交易机会）
    文件名格式: {YYYYMMDD}-{video_id}-{slug}.md，按文件名日期判断窗口
    有交易机会判定：标题或正文命中 TRADE_OPPORTUNITY_KEYWORDS
    """
    reports = []
    if not os.path.isdir(DOUYIN_ANALYSES_DIR):
        return reports
    # 窗口起点日期（UTC 时间戳 → 本地日期 YYYYMMDD）
    after_dt = datetime.fromtimestamp(after_ts_ms / 1000)
    after_day = after_dt.strftime("%Y%m%d")
    for f in sorted(glob.glob(os.path.join(DOUYIN_ANALYSES_DIR, "*.md"))):
        base = os.path.basename(f)
        if base == "INDEX.md" or base.startswith("_"):
            continue
        # 文件名日期前缀
        m = re.match(r"^(\d{8})-", base)
        if not m:
            continue
        fday = m.group(1)
        if fday < after_day:
            continue  # 早于窗口起点
        try:
            content = open(f, encoding="utf-8").read()
        except Exception:
            continue
        title = ""
        summary = ""
        for line in content.split("---", 2)[1].split("\n") if content.startswith("---") else []:
            if line.startswith("title:"):
                title = line.split(":", 1)[1].strip().strip("'\"")
            elif line.startswith("status:"):
                pass
        # 只取"一句话概括"段（防正文通用词误伤）
        body = content.split("---", 2)[2] if content.startswith("---") else content
        in_summary = False
        for line in body.split("\n"):
            line = line.strip()
            if line.startswith("## 一句话概括"):
                in_summary = True
                continue
            if in_summary and line and not line.startswith("#") and not line.startswith(">"):
                summary = line
                break
        text = title + " " + summary
        if any(kw in text for kw in TRADE_OPPORTUNITY_KEYWORDS):
            reports.append({
                "source": "douyin_doubao",
                "file": base,
                "title": title or base,
                "summary": f"标题：{title}；概括：{summary}",
            })
    return reports


def main():
    # 窗口计算：默认昨日16:00（本地时间）→ 现在
    hours_override = None
    if "--hours" in sys.argv:
        i = sys.argv.index("--hours")
        hours_override = float(sys.argv[i + 1])
    now = datetime.now(timezone.utc)
    if hours_override:
        after = now - timedelta(hours=hours_override)
    else:
        # 昨日16:00 本地 = UTC 前一日 08:00（东八区）
        after = now - timedelta(days=1)
        after = after.replace(hour=8, minute=0, second=0, microsecond=0)
        if after > now:
            after = now - timedelta(hours=18)
    after_ts = int(after.timestamp())
    print(f"增量窗口: {after.strftime('%Y-%m-%d %H:%M')} UTC → 现在 ({int(now.timestamp())})", file=sys.stderr)

    feeds_data = api_get("/feeds")
    feed_titles = {f["id"]: f.get("title", "未知") for f in feeds_data} if feeds_data else {}

    all_entries = []
    for status in ["unread", "read"]:
        offset = 0
        limit = 200
        while True:
            data = api_get("/entries", {
                "status": status, "after": str(after_ts),
                "limit": str(limit), "offset": str(offset), "direction": "desc",
            })
            if not data or not data.get("entries"):
                break
            entries = data["entries"]
            all_entries.extend(entries)
            offset += limit
            if len(entries) < limit:
                break
            time.sleep(0.2)

    seen = set()
    unique = []
    for e in all_entries:
        h = e.get("hash", "")
        if h and h not in seen:
            seen.add(h)
            unique.append(e)

    categorized = {"cn_finance": [], "en_finance": [], "tech_business": []}
    stats = {"core": 0, "tech": 0, "excluded": 0}

    for e in unique:
        feed_id = e.get("feed_id", 0)
        feed_title = feed_titles.get(feed_id, "未知")
        title = e.get("title", "").strip()
        content = strip_html(e.get("content", ""))
        if feed_id in EXCLUDED_FEEDS:
            stats["excluded"] += 1
            continue
        if feed_id in CORE_FINANCE_FEEDS:
            cat = CORE_FINANCE_FEEDS[feed_id]
            categorized[cat].append({
                "id": e["id"], "feed_title": feed_title, "title": title,
                "url": e.get("url", ""), "published_at": e.get("published_at", ""),
                "summary": content[:SUMMARY_MAX] + "..." if len(content) > SUMMARY_MAX else content,
            })
            stats["core"] += 1
            continue
        # 其他源：含金融关键词才保留为 tech_business
        if has_finance_keyword(title + " " + content):
            categorized["tech_business"].append({
                "id": e["id"], "feed_title": feed_title, "title": title,
                "url": e.get("url", ""), "published_at": e.get("published_at", ""),
                "summary": content[:SUMMARY_MAX] + "..." if len(content) > SUMMARY_MAX else content,
            })
            stats["tech"] += 1
        else:
            stats["excluded"] += 1

    for cat in categorized:
        categorized[cat].sort(key=lambda x: x.get("published_at", ""), reverse=True)

    out = {
        "window_start": after.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_end": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "categorized": categorized,
    }
    # 豆包分析报告（窗口内新增 + 有交易机会）作为新闻补充源
    douyin = get_douyin_reports(int(after_ts * 1000))
    out["douyin_doubao"] = douyin

    out_path = TSP_HOME + "/scripts/trading/news/raw/incremental_latest.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

    total = stats["core"] + stats["tech"]
    print(f"=== 增量新闻摘要（窗口 {after.strftime('%m-%d %H:%M')} → {now.strftime('%m-%d %H:%M')} UTC） ===")
    print(f"核心财经: {len(categorized['cn_finance'])} | 科技商业: {len(categorized['tech_business'])} | 英文: {len(categorized['en_finance'])} | 排除: {stats['excluded']}")
    print(f"豆包分析(有交易机会): {len(douyin)} 份")
    print("样例:")
    for i in categorized["cn_finance"][:5] + categorized["tech_business"][:5]:
        print(f"  [{i['feed_title']}] {i['title'][:60]}")
    for r in douyin[:5]:
        print(f"  [豆包] {r['title'][:60]}")


if __name__ == "__main__":
    main()