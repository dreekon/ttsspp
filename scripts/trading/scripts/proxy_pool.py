#!/usr/bin/env python3
"""
代理池 v2 — 懒加载模式
- 从公共源拉取代理列表（不预验证，轻量）
- 用的时候顺序取一个，测同花顺，不行就换下一个
- 踩过的坑记下来，避免重复踩

用法:
    from proxy_pool_v2 import ProxyPool
    pool = ProxyPool()
    
    for url in urls:
        proxy = pool.get()
        ...  # 用完不用管，自动轮换
"""
import os
import re
import json
import random
import time
import logging
import threading
from typing import Optional

import requests
from config import setup_logging

log = logging.getLogger(__name__)

# 公共代理源（仅HTTP，SOCKS5太慢排除）
PROXY_SOURCES = [
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt",
    "https://raw.githubusercontent.com/mertguvencli/http-proxy-list/main/proxy-list.data",
]

# 同花顺验证
TEST_URL = "http://q.10jqka.com.cn/thshy/detail/code/881121/"
TEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "http://q.10jqka.com.cn/",
    "Accept-Encoding": "gzip",
}

CACHE_FILE = os.path.expanduser("~/.hermes/cache/proxy_list.json")


class ProxyPool:
    """
    代理池（懒加载）
    
    拉取大量代理列表，但不预验证。
    每次 get() 返回下一个候选，自行判断是否可用。
    
    用法:
        pool = ProxyPool()
        for attempt in range(10):
            proxy = pool.get()
            try:
                r = requests.get(url, proxies=proxy, timeout=10)
                if "forbidden" in r.text.lower():
                    pool.report_bad(proxy)
                    continue
                # 成功！
                break
            except requests.RequestException:
                pool.report_bad(proxy)
    """
    
    def __init__(self):
        self._lock = threading.Lock()
        self._raw: list[str] = []     # 原始代理列表 ["ip:port", ...]
        self._idx = 0
        self._bad: set = set()         # 已确认不可用的
        self._last_fetch = 0
        self._load_cache()
    
    def _load_cache(self):
        if os.path.exists(CACHE_FILE):
            try:
                with open(CACHE_FILE) as f:
                    data = json.load(f)
                if isinstance(data, list):
                    self._raw = data
                    self._idx = 0
                    log.info(f"加载 {len(self._raw)} 个代理（缓存）")
            except (OSError, json.JSONDecodeError):
                log.exception('_load_cache failed')
                pass
    
    def _save_cache(self):
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        try:
            with open(CACHE_FILE, "w") as f:
                json.dump(self._raw[:2000], f)  # 存2000个
        except (OSError, TypeError):
                log.exception('_save_cache failed')
                pass
    
    def _fetch(self):
        """拉取新代理"""
        all_proxies = set()
        for url in PROXY_SOURCES:
            try:
                r = requests.get(url, timeout=10)
                if r.status_code == 200:
                    for line in r.text.strip().split("\n"):
                        line = line.strip()
                        if re.match(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+$", line):
                            all_proxies.add(line)
            except requests.RequestException:
                log.exception('_fetch: failed to fetch proxy source %s', url)
                continue
        
        # 去重，排除已确认坏的
        new = [p for p in all_proxies if p not in self._bad]
        random.shuffle(new)
        
        self._raw = new
        self._idx = 0
        self._last_fetch = time.time()
        self._save_cache()
        log.info(f"拉取代理: {len(all_proxies)}个，排除坏的后 {len(self._raw)}个")
    
    def get(self) -> dict:
        """获取下一个代理，自动拉取/轮换"""
        with self._lock:
            # 没有代理了，拉一批
            if not self._raw or self._idx >= len(self._raw):
                self._fetch()
            
            if not self._raw:
                return {}  # 空代理 = 直连
            
            # 取下一个
            addr = self._raw[self._idx]
            self._idx = (self._idx + 1) % len(self._raw)
            
            scheme = "socks5" if "108" in addr.split(":")[-1] else "http"
            return {
                "http": f"{scheme}://{addr}",
                "https": f"{scheme}://{addr}",
            }
    
    def report_bad(self, proxy: dict):
        """标记代理不可用"""
        if not proxy:
            return
        # 提取地址
        addr = proxy.get("http", "")
        if "://" in addr:
            addr = addr.split("://")[1]
        with self._lock:
            self._bad.add(addr)
    
    @property
    def size(self) -> int:
        return len(self._raw)


_default_pool = None


def get_proxy() -> dict:
    global _default_pool
    if _default_pool is None:
        _default_pool = ProxyPool()
    return _default_pool.get()


def report_bad(proxy: dict):
    global _default_pool
    if _default_pool:
        _default_pool.report_bad(proxy)


LOG_DIR = os.path.expanduser("~/doc/audit")

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="proxy-pool.log")
    
    pool = ProxyPool()
    print(f"池大小: {pool.size}")
    
    # 快速测试，找一个能用的
    for i in range(100):
        proxy = pool.get()
        if not proxy:
            print("没有代理了，用直连")
            break
        
        addr = proxy["http"].split("://")[1]
        try:
            r = requests.get(TEST_URL, proxies=proxy, headers=TEST_HEADERS, timeout=8)
            if r.status_code == 200 and "Nginx forbidden" not in r.text and len(r.text) > 1000:
                print(f"[{i+1}] ✅ {addr} 可用! {len(r.text)}B")
                break
            else:
                print(f"[{i+1}] ❌ {addr} 被封")
                pool.report_bad(proxy)
        except Exception as e:
            print(f"[{i+1}] ❌ {addr} {type(e).__name__}")
            pool.report_bad(proxy)
    else:
        print("100个代理都不可用，直连")
        # 测试直连
        r = requests.get(TEST_URL, headers=TEST_HEADERS, timeout=10)
        print(f"直连: {r.status_code} {'✅' if len(r.text)>1000 else '❌'}")
    
    print(f"最终池大小: {pool.size}")