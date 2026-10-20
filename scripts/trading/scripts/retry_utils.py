#!/usr/bin/env python3
"""
网络请求重试 + 超时验证 共享模块

所有需要 HTTP 请求的脚本统一引用此模块，确保：
1. 每个请求都有 timeout（默认 15s）
2. 失败自动重试（默认 3 次，指数退避）
3. 超时和连接错误明确区分
4. 可选的请求级别和全局级别降频

用法:
    from retry_utils import requests_get, requests_get_with_proxy

    # 普通 GET
    data = requests_get("https://qt.gtimg.cn/q=sh000001", timeout=10)

    # 带代理的 GET（同花顺）
    data = requests_get("http://q.10jqka.com.cn/thshy/", use_proxy=True, timeout=15)

    # 返回原始 response
    resp = requests_get("https://...", raw=True)

    # JSON 自动解析
    data = requests_get("https://api.example.com/data", as_json=True)
"""

import time
import random
import logging
from typing import Optional, Any, Callable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

# ─── 默认配置 ───
DEFAULT_TIMEOUT = 15        # 默认超时秒数
DEFAULT_RETRIES = 3         # 默认重试次数
DEFAULT_BACKOFF = 0.5       # 退避基数（秒）
MAX_BACKOFF = 10            # 最大退避

# ─── 代理配置（与 proxy_utils.py 一致） ───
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


def _make_session(
    retries: int = DEFAULT_RETRIES,
    backoff: float = DEFAULT_BACKOFF,
    use_proxy: bool = False,
    headers: Optional[dict] = None,
) -> requests.Session:
    """
    创建带重试策略的 requests Session

    retries:  最大重试次数
    backoff:  退避基数（秒），实际等待 = backoff * (2 ^ attempt)
    use_proxy: 是否使用 SOCKS5 代理
    """
    session = requests.Session()

    # 重试策略：对 GET 请求重试，覆盖连接错误、超时、5xx
    retry_strategy = Retry(
        total=retries,
        read=retries,
        connect=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST", "PUT", "DELETE", "HEAD"],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    if use_proxy:
        session.proxies.update(SOCKS5_PROXY)

    if headers:
        session.headers.update(headers)
    else:
        session.headers.update(THS_HEADERS)

    return session


def requests_get(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    use_proxy: bool = False,
    headers: Optional[dict] = None,
    raw: bool = False,
    as_json: bool = False,
    **kwargs,
) -> Any:
    """
    带重试 + 超时的 GET 请求

    url:        请求地址
    timeout:    超时秒数（默认 15）
    retries:    重试次数（默认 3）
    use_proxy:  是否走 SOCKS5 代理
    headers:    自定义请求头（覆盖默认）
    raw:        返回原始 Response 对象
    as_json:    自动解析 JSON
    **kwargs:   传给 requests.get 的其他参数

    返回:
        raw=True     → requests.Response
        as_json=True → 解析后的 dict/list
        其他         → response.text
    """
    session = _make_session(
        retries=retries,
        use_proxy=use_proxy,
        headers=headers,
    )

    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = session.get(url, timeout=timeout, **kwargs)

            # 检查是否被反爬拦截
            if resp.status_code in (403, 429):
                log.warning(
                    "[RETRY] %s HTTP %d (attempt %d/%d)",
                    url, resp.status_code, attempt + 1, retries + 1,
                )
                if attempt < retries:
                    wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                    time.sleep(wait)
                    continue
                resp.raise_for_status()

            resp.raise_for_status()

            if raw:
                return resp
            if as_json:
                return resp.json()
            return resp.text

        except (requests.ConnectionError, requests.Timeout) as e:
            last_error = e
            log.warning(
                "[RETRY] %s %s (attempt %d/%d)",
                url, type(e).__name__, attempt + 1, retries + 1,
            )
            if attempt < retries:
                wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                time.sleep(wait)
                continue

        except requests.RequestException as e:
            last_error = e
            log.warning(
                "[RETRY] %s %s (attempt %d/%d)",
                url, type(e).__name__, attempt + 1, retries + 1,
            )
            if attempt < retries:
                wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                time.sleep(wait)
                continue

    # 所有重试耗尽
    raise last_error or RuntimeError(f"All {retries + 1} retries exhausted for {url}")


def requests_post(
    url: str,
    data: Any = None,
    json_data: Any = None,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    use_proxy: bool = False,
    headers: Optional[dict] = None,
    raw: bool = False,
    as_json: bool = False,
    **kwargs,
) -> Any:
    """
    带重试 + 超时的 POST 请求

    参数同 requests_get，额外支持 data/json_data
    """
    session = _make_session(
        retries=retries,
        use_proxy=use_proxy,
        headers=headers,
    )

    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = session.post(
                url, data=data, json=json_data,
                timeout=timeout, **kwargs,
            )
            if resp.status_code in (403, 429):
                log.warning(
                    "[RETRY] POST %s HTTP %d (attempt %d/%d)",
                    url, resp.status_code, attempt + 1, retries + 1,
                )
                if attempt < retries:
                    wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                    time.sleep(wait)
                    continue
                resp.raise_for_status()

            resp.raise_for_status()

            if raw:
                return resp
            if as_json:
                return resp.json()
            return resp.text

        except (requests.ConnectionError, requests.Timeout) as e:
            last_error = e
            log.warning(
                "[RETRY] POST %s %s (attempt %d/%d)",
                url, type(e).__name__, attempt + 1, retries + 1,
            )
            if attempt < retries:
                wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                time.sleep(wait)
                continue

        except requests.RequestException as e:
            last_error = e
            log.warning(
                "[RETRY] POST %s %s (attempt %d/%d)",
                url, type(e).__name__, attempt + 1, retries + 1,
            )
            if attempt < retries:
                wait = min(MAX_BACKOFF, DEFAULT_BACKOFF * (2 ** attempt) + random.uniform(0, 1))
                time.sleep(wait)
                continue

    raise last_error or RuntimeError(f"All {retries + 1} retries exhausted for POST {url}")


def safe_get(
    url: str,
    timeout: int = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    use_proxy: bool = False,
    headers: Optional[dict] = None,
    **kwargs,
) -> Optional[str]:
    """
    安全 GET — 失败返回 None，不抛异常

    适合非关键路径（如板块数据兜底）
    """
    try:
        return requests_get(
            url, timeout=timeout, retries=retries,
            use_proxy=use_proxy, headers=headers, **kwargs,
        )
    except Exception as e:
        log.warning("[SAFE_GET] %s: %s", url, e)
        return None


def verify_connectivity(url: str, timeout: int = 10) -> bool:
    """快速验证 URL 是否可达（单次尝试，不重试）"""
    try:
        r = requests.get(url, timeout=timeout)
        return r.status_code < 500
    except Exception:
        return False
