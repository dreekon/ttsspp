#!/usr/bin/env python3
"""
概念成分股全量构建 — 同花顺概念详情页
- 从 akshare 获取概念列表
- 逐概念爬成分股（直连 + 重试）
- 写入 concept_stock_map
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
import os
import sys
import re
import time
import random
from db import get_conn
import logging
from datetime import datetime

from config import setup_logging
from retry_utils import requests_get as _retry_get, safe_get as _safe_get

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "concept-map.log")

# 全局限流
MIN_INTERVAL = 2.0  # 2秒间隔防封
JITTER = (0.5, 1.5)
_last_call = [0.0]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Referer": "http://q.10jqka.com.cn/gn/",
}

# 从 akshare 获取概念列表（一次性的）
def get_concept_list():
    sys.path.insert(0, TSP_HOME + "/scripts/trading-agents")
    os.environ.pop("http_proxy", None)
    os.environ.pop("https_proxy", None)
    os.environ.pop("HTTP_PROXY", None)
    os.environ.pop("HTTPS_PROXY", None)
    
    import akshare as ak
    df = ak.stock_board_concept_name_ths()
    return [(row["name"], row["code"]) for _, row in df.iterrows()]

def rate_limit():
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(*JITTER))
    _last_call[0] = time.time()

def get_stocks_for_concept(code: str) -> list[str]:
    """获取概念成分股（多页）"""
    stocks = []
    page = 1
    consecutive_fail = 0
    
    while page <= 50:  # 安全上限
        url = f"http://q.10jqka.com.cn/gn/detail/code/{code}/"
        if page > 1:
            url = f"http://q.10jqka.com.cn/gn/detail/code/{code}/page/{page}/"
        
        rate_limit()
        try:
            text = _retry_get(url, headers=HEADERS, timeout=15, retries=3)
            if text is None:
                consecutive_fail += 1
                if consecutive_fail >= 3:
                    break
                time.sleep(5)
                continue
        except Exception as e:
            log.warning(f"  {code} page{page} 请求失败: {e}")
            consecutive_fail += 1
            if consecutive_fail >= 3:
                break
            time.sleep(5)
            continue
        
        if "Nginx forbidden" in text:
            log.warning(f"  {code} page{page} 被封，等待 60 秒")
            time.sleep(60)
            continue
        
        consecutive_fail = 0
        
        # 解析表格
        tbody = None
        for m in re.finditer(r'<tbody[^>]*>(.*?)</tbody>', text, re.DOTALL):
            tbody = m.group(1)
            break
        
        if not tbody:
            break
        
        rows = re.findall(r'<tr[^>]*>.*?</tr>', tbody, re.DOTALL)
        if not rows:
            break
        
        page_stocks = []
        for row in rows:
            cells = re.findall(r'<td[^>]*>.*?</td>', row, re.DOTALL)
            if len(cells) >= 2:
                code_match = re.search(r'>(\d{6})<', cells[1]) or re.search(r'>(\d{6})<', cells[0])
                if code_match:
                    page_stocks.append(code_match.group(1))
        
        if not page_stocks:
            break
        
        stocks.extend(page_stocks)
        
        # 最后页
        if len(page_stocks) < 10:
            break
        
        page += 1
    
    return stocks

def main():
    log.info("=" * 60)
    log.info("概念成分股全量构建 · 启动")
    
    with get_conn() as conn:
    
        # 创建表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS concept_stock_map (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                concept_name TEXT NOT NULL,
                stock_code TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now', 'localtime')),
                UNIQUE(concept_name, stock_code)
            )
        """)

    
        # 获取概念列表
        log.info("获取概念列表...")
        concepts = get_concept_list()
        log.info(f"共 {len(concepts)} 个概念")
    
        # 已处理的概念（跳过已有数据的）
        done_concepts = set(
            r[0] for r in conn.execute(
                "SELECT DISTINCT concept_name FROM concept_stock_map"
            ).fetchall()
        )
        log.info(f"已有概念映射: {len(done_concepts)} 个")
        if done_concepts:
            concepts = [(n, c) for n, c in concepts if n not in done_concepts]
            log.info(f"待处理: {len(concepts)} 个")
    
        t_start = time.time()
        total_rows = conn.execute("SELECT COUNT(*) FROM concept_stock_map").fetchone()[0]
        failed_concepts = []
    
        for idx, (name, code) in enumerate(concepts, 1):
            try:
                stocks = get_stocks_for_concept(code)
            except Exception as e:
                log.warning(f"[{idx}/{len(concepts)}] {name}({code}) 失败: {e}")
                failed_concepts.append(name)
                continue
        
            new = 0
            for sc in stocks:
                conn.execute(
                    "INSERT OR IGNORE INTO concept_stock_map (concept_name, stock_code) VALUES (?, ?)",
                    (name, sc),
                )
                new += 1
        
            if new > 0:

                total_rows += new
        
            elapsed = time.time() - t_start
            rate = idx / (elapsed / 60) if elapsed > 0 else 0
            remaining = len(concepts) - idx
            eta = remaining / rate if rate > 0 else 0
            log.info(f"[{idx}/{len(concepts)}] {name:<20} code={code}  成分股={len(stocks):>3d}只  新映射={new:>3d}  累计={total_rows}  ETA={eta:.0f}分")
    
        elapsed = time.time() - t_start
        concept_cnt = conn.execute("SELECT COUNT(DISTINCT concept_name) FROM concept_stock_map").fetchone()[0]
        stock_cnt = conn.execute("SELECT COUNT(DISTINCT stock_code) FROM concept_stock_map").fetchone()[0]
        row_cnt = conn.execute("SELECT COUNT(*) FROM concept_stock_map").fetchone()[0]
    
        log.info("=" * 60)
        log.info(f"完成！耗时 {elapsed/60:.1f} 分钟")
        log.info(f"概念: {concept_cnt} 个")
        log.info(f"股票: {stock_cnt} 只")
        log.info(f"映射: {row_cnt} 条")
        if failed_concepts:
            log.info(f"失败概念({len(failed_concepts)}): {', '.join(failed_concepts[:10])}")

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="concept-map.log")
    main()
