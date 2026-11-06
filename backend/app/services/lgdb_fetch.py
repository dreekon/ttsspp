"""LGDB 直连取数的统一重试/退避（M13）。

读服务会**成簇**返回空 body：同一请求连发几次，结果在正常 JSON 与 0 字节之间随机跳
（`日k:002149` 连续 4 次空、紧接着同批 7/7 正常）。原先各调用点用 0.12s 短重试，
正好连穿整簇，表现为整页数据忽有忽无。

口径：

- **空 body** → 按 2s / 5s / 10s 退避（跨过整簇）；
- **网络异常/非法载荷** → 仍用短退避，避免故障时把一次请求拖成分钟级；
- 每次失败都带 `what`（含表名/键/代码/日期）写日志，便于事后定位是哪条键。
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

import httpx

from app.services.lgdb_endpoint import LGDB_URL

logger = logging.getLogger(__name__)

EMPTY_BODY_BACKOFF = (2.0, 5.0, 10.0)
ERROR_BACKOFF = (0.12, 0.24, 0.48)


def request_json(
    client: httpx.Client,
    params: dict[str, str],
    *,
    timeout: float = 10.0,
    attempts: int = 3,
    what: str = "",
    accept: Callable[[Any], bool] | None = None,
) -> Any | None:
    """GET LGDB 并返回 JSON；重试耗尽返回 None（调用方决定降级）。"""
    last: Exception | None = None
    empty_streak = 0
    for i in range(attempts):
        try:
            resp = client.get(LGDB_URL, params=params, timeout=timeout)
            resp.raise_for_status()
            if not resp.text.strip():
                empty_streak += 1
                last = ValueError("empty body")
                delay = EMPTY_BODY_BACKOFF[
                    min(empty_streak - 1, len(EMPTY_BODY_BACKOFF) - 1)
                ]
            else:
                payload = resp.json()
                if accept is None or accept(payload):
                    return payload
                last = ValueError(f"unexpected payload: {str(payload)[:60]}")
                delay = ERROR_BACKOFF[min(i, len(ERROR_BACKOFF) - 1)]
        except Exception as exc:  # noqa: BLE001 — 网络/解析异常都走同一重试
            last = exc
            delay = ERROR_BACKOFF[min(i, len(ERROR_BACKOFF) - 1)]
        if i + 1 < attempts:
            time.sleep(delay)
    logger.warning(
        "LGDB %s 失败（%d 次，最后错误: %s）", what or params, attempts, last
    )
    return None


def keys(
    client: httpx.Client,
    table: str,
    *,
    timeout: float = 10.0,
    attempts: int = 3,
) -> list | None:
    """`cmd=keys` —— 返回非空列表，否则 None。"""
    value = request_json(
        client,
        {"cmd": "keys", "t": table, "json": "1"},
        timeout=timeout,
        attempts=attempts,
        what=f"keys {table}",
        accept=lambda v: isinstance(v, list) and bool(v),
    )
    return value if isinstance(value, list) else None


def get(
    client: httpx.Client,
    key: str,
    *,
    timeout: float = 10.0,
    attempts: int = 3,
) -> dict | None:
    """`cmd=get` —— 单键，兼容 `[dict]` 包装。"""
    value = request_json(
        client,
        {"cmd": "get", "t": key, "json": "1"},
        timeout=timeout,
        attempts=attempts,
        what=f"get {key}",
        accept=lambda v: isinstance(v, (dict, list)) and bool(v),
    )
    if isinstance(value, list):
        value = value[0] if value else None
    return value if isinstance(value, dict) else None


def vals(
    client: httpx.Client,
    key: str,
    *,
    timeout: float = 15.0,
    attempts: int = 3,
) -> list | None:
    """`cmd=vals` —— 前缀/通配键，返回非空行列表。"""
    value = request_json(
        client,
        {"cmd": "vals", "t": key, "json": "1"},
        timeout=timeout,
        attempts=attempts,
        what=f"vals {key}",
        accept=lambda v: isinstance(v, list) and bool(v),
    )
    return value if isinstance(value, list) else None
