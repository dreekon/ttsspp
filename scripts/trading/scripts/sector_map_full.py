#!/usr/bin/env python3
"""
行业归属全量补全 — 同花顺行业板块成分股爬取 + FNOS代理池
- 从同花顺 thshy 首页获取所有行业板块代码
- 逐行业拉成分股（分页，每页20只）
- 用 FNOS 代理池轮换（被封自动换）
- 写入 stock_sector_map（INSERT OR REPLACE）
"""
import os
import re
import json
import time
import random
import logging
from datetime import datetime

import yaml
from db import get_conn
from config import setup_logging, settings
from retry_utils import requests_get as _retry_get, safe_get as _safe_get

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "sector-map-full.log")

log = logging.getLogger(__name__)

PROXY_URL = "http://10.10.10.20:8899/fnos_all.yaml"
PROXY_CACHE = os.path.expanduser("~/.hermes/cache/fnos_proxies.json")

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "http://q.10jqka.com.cn/thshy/",
    "Accept-Encoding": "gzip",
}

MIN_INTERVAL = 1.2
JITTER = (0.3, 0.8)
_last_call = [0.0]

# 代理池
_proxies_cache = None
_proxy_idx = [0]

def _load_proxies() -> list[dict]:
    """加载FNOS代理"""
    global _proxies_cache
    if _proxies_cache is not None:
        return _proxies_cache
    
    # 优先缓存
    if os.path.exists(PROXY_CACHE):
        with open(PROXY_CACHE) as f:
            cached = json.load(f)
        if cached:
            _proxies_cache = cached
            return cached
    
    # 重新拉取验证
    log.info("拉取FNOS代理列表...")
    text = _safe_get(PROXY_URL, timeout=10, retries=2)
    if text is None:
        log.warning("无法获取FNOS代理列表")
        return []
    data = yaml.safe_load(text)
    all_proxies = data.get("proxies", [])
    http_list = [p for p in all_proxies if p.get("type") in ("http", "socks5")]
    
    working = []
    # 只要前20个已缓存的或快速验证
    for p in http_list[:20]:
        scheme = p.get("type", "http")
        addr = f"{scheme}://"
        if p.get("username"):
            addr += f"{p['username']}:{p.get('password', '')}@"
        addr += f"{p['server']}:{p['port']}"
        proxy = {"http": addr, "https": addr}
        try:
            text = _safe_get("http://q.10jqka.com.cn/thshy/detail/code/881121/",
                             proxies=proxy, headers=HEADERS, timeout=8, retries=1)
            if text and "Nginx forbidden" not in text and len(text) > 1000:
                working.append({"proxy": addr, "server": p["server"], "port": p["port"]})
        except Exception:
                log.exception('verify_proxy failed')
                continue
    
    log.info(f"验证通过: {len(working)} / {len(http_list[:20])}")
    _proxies_cache = working
    os.makedirs(os.path.dirname(PROXY_CACHE), exist_ok=True)
    with open(PROXY_CACHE, "w") as f:
        json.dump(working, f)
    return working

def get_proxy() -> dict:
    """轮换获取代理"""
    proxies = _load_proxies()
    if not proxies:
        return {}
    idx = _proxy_idx[0] % len(proxies)
    _proxy_idx[0] = (idx + 1) % len(proxies)
    p = proxies[idx]
    return {"http": p["proxy"], "https": p["proxy"]}

def report_bad(proxy: dict):
    """标记代理不可用"""
    global _proxies_cache
    if not proxy or not _proxies_cache:
        return
    bad_url = proxy.get("http", "")
    _proxies_cache = [p for p in _proxies_cache if p["proxy"] != bad_url]
    log.info(f"移除坏代理，剩余 {len(_proxies_cache)} 个")

def rate_limit():
    wait = MIN_INTERVAL - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait + random.uniform(*JITTER))
    _last_call[0] = time.time()

def get(url: str, retry: int = 3) -> str:
    """代理GET，自动轮换，返回文本"""
    for attempt in range(retry * 2):  # retry*2 次换代理机会
        rate_limit()
        proxy = get_proxy()
        try:
            text = _retry_get(url, proxies=proxy or None, headers=HEADERS, timeout=15, retries=2)
            if text is None:
                continue
            if "Nginx forbidden" in text or "forbidden" in text.lower():
                if proxy:
                    report_bad(proxy)
                log.warning(f"被封，换代理重试 (attempt {attempt+1})")
                continue
            return text
        except Exception as e:
            if proxy:
                report_bad(proxy)
            log.warning(f"代理失败 {type(e).__name__}，换代理重试 (attempt {attempt+1})")
            continue
    raise RuntimeError(f"请求 {url} 失败，所有代理均不可用")

def get_sector_list() -> list[tuple[str, str]]:
    """获取同花顺行业列表"""
    text = get("http://q.10jqka.com.cn/thshy/")
    
    sectors = []
    for m in re.finditer(r'<a[^>]*href="[^"]*/thshy/detail/code/(\d{6})/[^"]*"[^>]*>([^<]+)</a>', text):
        code, name = m.group(1), m.group(2).strip()
        sectors.append((code, name))
    
    # 去重
    seen = set()
    unique = []
    for code, name in sectors:
        if code not in seen:
            seen.add(code)
            unique.append((code, name))
    return unique

def get_stocks_for_sector(code: str) -> list[str]:
    """获取行业板块成分股（可能多页）"""
    stocks = []
    page = 1
    while True:
        url = f"http://q.10jqka.com.cn/thshy/detail/code/{code}/"
        if page > 1:
            url = f"http://q.10jqka.com.cn/thshy/detail/code/{code}/page/{page}/"
        
        try:
            text = get(url)
        except RuntimeError:
            break
        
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
                code_match = re.search(r'>(\d{6})<', cells[1])
                if code_match:
                    page_stocks.append(code_match.group(1))
        
        if not page_stocks:
            break
        
        stocks.extend(page_stocks)
        
        # 如果是最后一页（少于20只）
        if len(page_stocks) < 20:
            break
        
        page += 1
    
    return stocks

def main():
    log.info("=" * 60)
    log.info("行业映射全量补全 · 启动")
    log.info(f"DB: {settings.DB_PATH}")
    
    with get_conn() as conn:
    
    # 获取行业列表
        sectors = get_sector_list()
        log.info(f"获取到 {len(sectors)} 个行业板块")
    
        existing = conn.execute("SELECT COUNT(*) FROM stock_sector_map").fetchone()[0]
        log.info(f"stock_sector_map 已有 {existing} 只股票（将全量覆盖）")
    
        t_start = time.time()
        total_new = 0
    
        for idx, (code, name) in enumerate(sectors, 1):
        # 跳过已有足够覆盖的行业（≥20只视为完整）
            cnt = conn.execute("SELECT COUNT(*) FROM stock_sector_map WHERE sector=?", (name,)).fetchone()[0]
            if cnt >= 20:
                elapsed = time.time() - t_start
                rate = idx / (elapsed / 60) if elapsed > 0 else 0
                log.info(f"[{idx}/{len(sectors)}] {name:<20} code={code}  成分股=跳过(已有{cnt}只)  累计新增={total_new}")
                continue
        
            try:
                stocks = get_stocks_for_sector(code)
            except Exception as e:
                log.warning(f"  {name}({code}) 获取失败: {e}")
                stocks = []
        
            new = 0
            for stock_code in stocks:
                existing_sector = conn.execute(
                    "SELECT sector FROM stock_sector_map WHERE code=?", (stock_code,)
                ).fetchone()
                if existing_sector and existing_sector[0] != name:
                # 已有其他行业，跳过（行业不应冲突）
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO stock_sector_map (code, name, sector) VALUES (?, '', ?)",
                    (stock_code, name),
                )
                new += 1
        
            if new > 0:

                total_new += new
        
            elapsed = time.time() - t_start
            rate = idx / (elapsed / 60) if elapsed > 0 else 0
            log.info(f"[{idx}/{len(sectors)}] {name:<20} code={code}  成分股={len(stocks):>3d}只  新映射={new:>3d}只  速率={rate:.1f}行业/分  累计新增={total_new}")
    
        total = conn.execute("SELECT COUNT(*) FROM stock_sector_map").fetchone()[0]
        still_missing = conn.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT code FROM stock_klines
                WHERE code NOT IN (SELECT DISTINCT code FROM stock_sector_map)
            )
        """).fetchone()[0]
    
        elapsed = time.time() - t_start
        log.info("=" * 60)
        log.info(f"完成！耗时 {elapsed/60:.1f} 分钟")
        log.info(f"stock_sector_map: {total} 只股票")
        log.info(f"仍有缺: {still_missing} 只")

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="sector-map-full.log")
    main()
    