#!/usr/bin/env python3
"""验证FNOS代理对同花顺连通性 + 写入缓存"""
import yaml
import json
import requests
import concurrent.futures
import os
import time
import sys
import logging

PROXY_URL = "http://10.10.10.20:8899/fnos_all.yaml"
TEST_URL = "http://q.10jqka.com.cn/thshy/detail/code/881121/"
TEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "http://q.10jqka.com.cn/",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip",
}
log = logging.getLogger(__name__)
CACHE_FILE = os.path.expanduser("~/.hermes/cache/fnos_proxies.json")
TIMEOUT = 10


def test_one(p):
    """测试单个代理"""
    scheme = p.get("type", "http")
    addr = f"{scheme}://"
    if p.get("username"):
        addr += f"{p['username']}:{p.get('password', '')}@"
    addr += f"{p['server']}:{p['port']}"
    
    proxy = {"http": addr, "https": addr}
    try:
        r = requests.get(TEST_URL, proxies=proxy, headers=TEST_HEADERS, timeout=TIMEOUT)
        ok = r.status_code == 200 and "Nginx forbidden" not in r.text and len(r.text) > 1000
        if ok:
            return {"proxy": addr, "server": p['server'], "port": p['port'], "name": p.get('name',''), "type": scheme}
    except requests.RequestException:
        log.exception('test_one: proxy %s failed', addr)
        pass
    return None


def main():
    # 拉取YAML
    print("拉取FNOS代理列表...")
    r = requests.get(PROXY_URL, timeout=10)
    data = yaml.safe_load(r.text)
    all_proxies = data.get("proxies", [])
    
    # 只取http/socks5
    candidates = [p for p in all_proxies if p.get("type") in ("http", "socks5")]
    print(f"HTTP/SOCKS5: {len(candidates)}个")
    
    # 批量测试
    print(f"测试中（并行{TIMEOUT}秒超时）...")
    t0 = time.time()
    working = []
    
    with concurrent.futures.ThreadPoolExecutor(max_workers=30) as ex:
        futures = {ex.submit(test_one, p): p for p in candidates}
        for f in concurrent.futures.as_completed(futures):
            result = f.result()
            if result:
                working.append(result)
                if len(working) <= 5:
                    print(f"  ✅ {result['server']}:{result['port']} ({result['name'][:20]})")
    
    elapsed = time.time() - t0
    print(f"\n完成！{elapsed:.0f}秒")
    print(f"可用代理: {len(working)}/{len(candidates)}")
    
    # 缓存
    os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
    with open(CACHE_FILE, "w") as f:
        json.dump(working, f, ensure_ascii=False, indent=2)
    print(f"缓存: {CACHE_FILE} ({len(working)}个)")


if __name__ == "__main__":
    main()