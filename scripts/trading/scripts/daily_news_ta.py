#!/usr/bin/env python3
"""
每日新闻采集 — 使用 TradingAgents 的新闻模块（替代原华尔街见闻爬虫）
数据源：财联社(CLS) + 东财7x24全球 + 东财个股搜索

输出：Markdown 到 stdout，供 hermes cron 投递 + 保存到 ~/projects/data/news/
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
import sys
import os
import json
import logging
from datetime import datetime, timedelta

# 加载 TradingAgents
sys.path.insert(0, TSP_HOME + "/scripts/trading-agents")
from tradingagents.dataflows.a_stock import get_global_news, get_news
log = logging.getLogger(__name__)
from db import get_conn
from config import settings
SAVE_DIR = os.path.expanduser("~/projects/data/news")
os.makedirs(SAVE_DIR, exist_ok=True)

# ─── 持仓列表 ───
HOLDINGS = [
    ("159622", "创新药AH"),
    ("600783", "鲁信创投"),
    ("000063", "中兴通讯"),
]

# ─── 持仓相关概念（用于板块跟踪） ───
HOLDING_CONCEPTS = {
    "创新药AH": ["医药", "创新药", "CRO", "医疗服务", "生物医药", "AH股"],
    "鲁信创投": ["创投", "股权投资", "金融"],
    "中兴通讯": ["通信", "5G", "交换机", "光模块", "算力"],
}

def get_market_snapshot():
    """从本地 DB 查最近交易日大盘"""
    if not os.path.exists(settings.DB_PATH):
        return None
    try:
        with get_conn() as conn:
            rows = conn.execute("""
                SELECT name, date, close, pct_chg FROM daily_kline
                WHERE code IN ('000001','399001','399006','000688')
                  AND date = (SELECT MAX(date) FROM daily_kline WHERE code='000001')
                ORDER BY CASE code
                  WHEN '000001' THEN 1 WHEN '399001' THEN 2
                  WHEN '399006' THEN 3 WHEN '000688' THEN 4
                END
            """).fetchall()

        names = {"000001": "上证指数", "399001": "深证成指",
                 "399006": "创业板指", "000688": "科创50"}
        market = []
        for code, date, close, chg in rows:
            n = names.get(code, code)
            sign = "+" if chg and chg >= 0 else ""
            market.append(f"{n}  {close}  ({sign}{chg:.2f}%)")
        return {"date": date, "lines": market}
    except Exception:
        log.exception('get_market_snapshot failed')
        return None

def main():
    now = datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    weekday = "一二三四五六日"[now.weekday()]
    lookback = 3  # 3天新闻

    lines = []
    def out(s=""): lines.append(s)

    out(f"# 📰 每日新闻采集 · {date_str} 周{weekday}")
    out("")

    # ── 大盘 ──
    mkt = get_market_snapshot()
    if mkt:
        out(f"**大盘行情 ({mkt['date']})**")
        for l in mkt["lines"]:
            out(f"  {l}")
        out("")

    # ── 全球财经要闻 ──
    out("━━━ 全球财经要闻 ━━━")
    out("")
    try:
        global_news = get_global_news(
            curr_date=date_str,
            look_back_days=lookback,
            limit=15,
        )
        out(global_news)
    except Exception as e:
        out(f"（全球新闻采集异常: {e}）")
    out("")

    # ── 持仓个股新闻 ──
    out("━━━ 持仓个股新闻 ━━━")
    out("")
    for code, name in HOLDINGS:
        start = (now - timedelta(days=lookback)).strftime("%Y-%m-%d")
        out(f"**{name}({code})**")
        try:
            news = get_news(code, start, date_str)
            if news and "No news found" not in news:
                # 提取新闻标题行
                for line in news.split("\n"):
                    if line.startswith("### "):
                        out(f"  - {line[4:]}")
            else:
                out("  （无相关新闻）")
        except Exception as e:
            out(f"  （采集异常: {e}）")
        out("")

    # ── 保存到文件 ──
    report = "\n".join(lines)
    save_path = os.path.join(SAVE_DIR, f"news_{date_str}.md")
    with open(save_path, "w", encoding="utf-8") as f:
        f.write(report + "\n")

    # 输出到 stdout
    sys.stdout.write(report + "\n")

if __name__ == "__main__":
    main()
