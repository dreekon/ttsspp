#!/usr/bin/env python3
"""每日财经简报 — 华尔街见闻 + 大盘行情
输出 Markdown 到 stdout，供 cron 投递。
"""
import subprocess, json, sys, os, time, sqlite3, logging
from datetime import datetime
from pathlib import Path
log = logging.getLogger(__name__)
from db import get_conn
from config import settings

SESSION = "yp9jcaan"
ENV = os.environ.copy()
ENV.setdefault("DISPLAY", ":0")
ENV.setdefault("XAUTHORITY", "/run/sddm/xauth_dXmcdL")

def shq(s): return "'" + s.replace("'", "'\\''") + "'"

def browser(cmd, timeout=25):
    full = f"opencli browser {SESSION} {cmd}"
    r = subprocess.run(full, shell=True, capture_output=True, text=True, timeout=timeout, env=ENV)
    if r.returncode != 0: return ""
    return r.stdout.strip()

def ext_json(text):
    if not text: return []
    try: return json.loads(text)
    except json.JSONDecodeError:
        log.exception('ext_json: failed to parse JSON')
        s, e = text.find("["), text.rfind("]") + 1
        if s>=0 and e>s:
            try: return json.loads(text[s:e])
            except json.JSONDecodeError:
                log.exception('ext_json: inner parse failed')
                pass
    return []

def fetch_news():
    """华尔街见闻头条"""
    browser('open "https://wallstreetcn.com/"')
    time.sleep(3)
    js = (
        "JSON.stringify("
        "Array.from(document.querySelectorAll('h2,h3,.article-title,a[class*=title]'))"
        ".slice(0,22).map(function(e){return (e.textContent||'').trim().substring(0,120);})"
        ".filter(function(t){return t.length>5;})"
        ")"
    )
    return ext_json(browser(f'eval {shq(js)}'))

def get_market():
    """从本地 DB 查最近交易日大盘"""
    if not os.path.exists(settings.DB_PATH): return None
    try:
        with get_conn() as conn:
        # Get latest date from daily_market or any index data
            rows = conn.execute("""
                SELECT name, date, close, pct_chg FROM daily_kline
                WHERE code IN ('000001','399001','399006','000688')
                  AND date = (SELECT MAX(date) FROM daily_kline WHERE code='000001')
                ORDER BY CASE code
                  WHEN '000001' THEN 1 WHEN '399001' THEN 2
                  WHEN '399006' THEN 3 WHEN '000688' THEN 4
                END
            """).fetchall()

        names = {"000001":"上证指数","399001":"深证成指","399006":"创业板指","000688":"科创50"}
        market = []
        for code, date, close, chg in rows:
            n = names.get(code, code)
            sign = "+" if chg and chg >= 0 else ""
            market.append(f"{n}  {close}  ({sign}{chg:.2f}%)")
        return {"date": date, "lines": market}
    except Exception:
        log.exception('get_market failed')
        return None

# ===== MAIN =====
now = datetime.now()
date_cn = "一二三四五六日"[now.weekday()]
date_str = now.strftime('%Y-%m-%d')
lines_out = []
def out(s=""): lines_out.append(s)

out(f"# 📊 每日财经简报 · {date_str} 周{date_cn}")
out("")

# 大盘
mkt = get_market()
if mkt:
    out(f"**大盘行情 ({mkt['date']})**")
    for l in mkt["lines"]:
        out(f"  {l}")
    out("")

# 新闻
out("**华尔街见闻头条**")
news = fetch_news()
if news:
    for i, item in enumerate(news[:20], 1):
        out(f"  {i}. {item}")
else:
    out("  （采集异常）")
out("")

out("---")
out(f"采集时间: {now.strftime('%H:%M')}")
out("来源: 华尔街见闻")

# 写入文件
save_dir = os.path.expanduser("~/projects/data/news")
os.makedirs(save_dir, exist_ok=True)
save_path = os.path.join(save_dir, f"{date_str}.md")
with open(save_path, "w", encoding="utf-8") as f:
    f.write("\n".join(lines_out) + "\n")

# 输出到 stdout（供 cron 投递）
sys.stdout.write("\n".join(lines_out) + "\n")
