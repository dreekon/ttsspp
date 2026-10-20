#!/usr/bin/env python3
"""
代理 + 频率控制共享模块
所有需要走 SOCKS5 代理访问同花顺(10jqka)的脚本统一引用此模块

用法:
    from proxy_utils import proxied_session, rate_limiter, SOCKS5_PROXY

    # 方式1: 直接获取 session
    sess = proxied_session()
    r = sess.get('http://d.10jqka.com.cn/...')

    # 方式2: 手动传 proxies
    r = requests.get(url, proxies=SOCKS5_PROXY, timeout=15)

    # 方式3: 大循环降频
    limiter = rate_limiter()
    for code in codes:
        limiter.wait(idx, total)
        ...
"""

import os
import time
import logging
from typing import Optional

import requests
from config import setup_logging
from retry_utils import requests_get as _retry_get, requests_post as _retry_post

log = logging.getLogger(__name__)

# ─── SOCKS5 代理配置 ───
SOCKS5_HOST = "10.10.10.253"
SOCKS5_PORT = 1080
SOCKS5_PROXY = {
    "http": f"socks5h://{SOCKS5_HOST}:{SOCKS5_PORT}",
    "https": f"socks5h://{SOCKS5_HOST}:{SOCKS5_PORT}",
}

# ─── 同花顺反爬 Header ───
THS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def proxied_session(headers: Optional[dict] = None) -> requests.Session:
    """
    创建带 SOCKS5 代理 + 反爬 Header 的 requests Session
    """
    sess = requests.Session()
    sess.proxies.update(SOCKS5_PROXY)
    sess.headers.update(headers or THS_HEADERS)
    return sess


def get_with_proxy(url: str, timeout: int = 15, **kwargs) -> requests.Response:
    """
    通过 SOCKS5 代理发 GET 请求（自动处理重试+超时）
    返回原始 Response 对象
    """
    return _retry_get(url, timeout=timeout, use_proxy=True, raw=True, **kwargs)


# ─── 频率控制 ───

class RateLimiter:
    """
    大循环（如K线拉取）降频限流器

    用法:
        limiter = RateLimiter(
            min_interval=0.5,    # 每只间隔
            batch_100_pause=5,   # 每100只休
            batch_200_pause=20,  # 每200只休
            max_consecutive_fail=5,  # 连续失败后长休
            fail_pause=600,      # 连续失败长休秒数
        )
        for idx, code in enumerate(codes, 1):
            limiter.wait(idx, total)
            ...
            limiter.report_fail() if failed else limiter.reset_fail()
    """

    def __init__(
        self,
        min_interval: float = 0.5,
        batch_100_pause: float = 5,
        batch_200_pause: float = 20,
        max_consecutive_fail: int = 5,
        fail_pause: float = 600,
    ):
        self.min_interval = min_interval
        self.batch_100_pause = batch_100_pause
        self.batch_200_pause = batch_200_pause
        self.max_consecutive_fail = max_consecutive_fail
        self.fail_pause = fail_pause
        self._consecutive_fail = 0

    def wait(self, idx: int, total: int):
        """根据序号和总数执行降频等待"""
        # 连续失败保护
        if self._consecutive_fail >= self.max_consecutive_fail:
            log.warning(f"连续{self._consecutive_fail}次失败 · 暂停{self.fail_pause}秒")
            time.sleep(self.fail_pause)
            self._consecutive_fail = 0

        # 基础间隔
        time.sleep(self.min_interval)

        # 批量休息 — 200只的休息覆盖100只，用 elif 避免叠加
        if idx % 200 == 0:
            time.sleep(self.batch_200_pause)
        elif idx % 100 == 0:
            time.sleep(self.batch_100_pause)

    def report_fail(self):
        self._consecutive_fail += 1

    def reset_fail(self):
        self._consecutive_fail = 0


# ─── 403 保护（检测到 429/403 自动切换回退）───
def is_blocked(response: requests.Response) -> bool:
    """判断是否被反爬拦截"""
    return response.status_code in (403, 429)


LOG_DIR = os.path.expanduser("~/doc/audit")

# ─── 自测 ───
if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="proxy-utils.log")

    # 测试代理连通性
    try:
        r = get_with_proxy("http://d.10jqka.com.cn/v6/line/hs_000001/00/2026.js", timeout=10)
        print(f"同花顺K线: {r.status_code} {len(r.text)}B")
    except Exception as e:
        print(f"同花顺K线失败: {e}")

    try:
        r = get_with_proxy("http://q.10jqka.com.cn/thshy/", timeout=10)
        print(f"同花顺板块: {r.status_code} {len(r.text)}B")
    except Exception as e:
        print(f"同花顺板块失败: {e}")