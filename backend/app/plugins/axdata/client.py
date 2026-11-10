"""AxData 只读 HTTP 客户端 —— 唯一知道 AxData 报文长什么样的地方。

为什么单独一层
--------------
AxData(本地数据平台, 默认 `http://127.0.0.1:8666`) 有两条物理上不可合并的通道:

- `POST /v1/query`     只读**已入库**数据 (`stock_basic_exchange/trade_cal/daily/
                       adj_factor/minute/sector_member`), 永不请求第三方源;
- `POST /v1/request/{interface}` 临时请求源端 (实时快照), **不落库**。

provider 层只认本模块返回的**原始 dict**, 一切单位/代码换算收敛在 `mapping.py`。
本模块不 import `app.services.*`, 也不做任何口径换算 (只做「失败归一」)。

错误语义 (对齐 `docs/plugin-development.md` §错误语义)
----------------------------------------------------
| AxData 表现 | 本模块行为 |
| --- | --- |
| 连接拒绝 / 超时 / 5xx / 401 | 抛 `AxDataClientError`(⊂ `ProviderRequestError`) |
| HTTP 404 + `{"detail": ...}` (未知表/未知字段) | 抛 `AxDataClientError`, 消息带 detail |
| HTTP 200 且 `meta.count == 0` | 正常返回空列表 (合法空窗口, 不是失败) |
| HTTP 200 但 `success != true` / 无 `data` 键 | 抛 `AxDataClientError` + ERROR 日志 (不猜) |

`/health` 是唯一**永不抛**的方法: 它服务于 `plugin.yaml` 的 `check` 探针, 探针
失败必须表现为「插件灰显 + 原因」, 不能把后端启动打断。

分页
----
`/v1/query` 的 `limit` 上限是 100000 (实测 openapi `maximum: 100000`), 且**没有
offset**。因此「结果被截断」只能用 `meta.count == limit` 判定, 唯一的续取手段是
**把日期窗口切半**。同一自然日仍超限 → 无路可退, 必须抛错 (宁可失败也不静默
少数据, 见 AC-8)。
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx

from app.data_providers.base import ProviderRequestError
from app.plugins.axdata import mapping

logger = logging.getLogger(__name__)

# 默认走回环: AxData 与 TSP 同机部署, 且个人自用场景不该对内网开放
DEFAULT_BASE_URL = "http://127.0.0.1:8666"
BASE_URL_ENV = "AXDATA_API_BASE"
API_TOKEN_ENV = "AXDATA_API_TOKEN"
# 设置页「先探后存」写入 secrets.json 的字段名 (loader 按 f"{name}_api_key" 约定)
SECRETS_FIELD = "axdata_api_key"

DEFAULT_TIMEOUT_S = 10.0
PROBE_TIMEOUT_S = 2.0
# /v1/query 的 limit 硬上限 (实测 openapi QueryRequest.limit.maximum)
PAGE_LIMIT_MAX = 100_000
# 页数上限: 十万行/页 × 500 页 = 5000 万行, 远超 daily 全量 (2000 万行),
# 触发即说明窗口切分逻辑出了问题, 必须报错而不是无限翻页。
MAX_PAGES = 500


class AxDataClientError(ProviderRequestError):
    """AxData 明确失败 (连接/超时/4xx/5xx/结构异常)。调用方必须标记失败。"""


def get_api_token() -> str | None:
    """读取 AxData Bearer Token。secrets.json 优先, 环境变量兜底; 都无则 None。

    AxData 默认 `auth_enabled=false` (回环免鉴权), 因此**空 Token 是合法状态**,
    不能像 fuyao 那样把「无 Key」当成不可用。
    """
    from app import secrets_store

    token = secrets_store.get_env_backed_secret(SECRETS_FIELD, API_TOKEN_ENV)
    return token or None


def _detail_of(resp: httpx.Response) -> str:
    """从错误响应里取可读原因 (FastAPI 的 detail / AxData 的 error.message)。"""
    try:
        payload = resp.json()
    except ValueError:
        return (resp.text or "").strip()[:200] or "无响应体"
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "").strip()
            code = str(error.get("code") or "").strip()
            if message:
                return f"{code}: {message}" if code else message
        if isinstance(detail, list):
            return str(detail)[:200]
    return str(payload)[:200]


def _clean_filters(filters: dict[str, Any]) -> dict[str, Any]:
    """剔除空过滤器: `None` 值会让 AxData 变成「等于 null」的精确匹配, 必须去掉。

    列表值里的 `None` 元素同理剔除; 剔空后的列表整体丢弃 (否则会匹配 0 行)。
    """
    cleaned: dict[str, Any] = {}
    for key, value in filters.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple, set)):
            items = [item for item in value if item is not None]
            if items:
                cleaned[key] = items
            continue
        cleaned[key] = value
    return cleaned


class AxDataClient:
    """AxData HTTP 客户端。线程安全 (httpx.Client 自身线程安全), 只读。

    base_url/token 显式传入便于测试注入假服务; 不传时读环境变量 + secrets.json。
    """

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.base_url = (base_url or os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
        self.token = token if token is not None else get_api_token()
        self.timeout = float(timeout)
        self._client: httpx.Client | None = None

    # ---- 传输层 ----
    def _http(self) -> httpx.Client:
        if self._client is None:
            # trust_env=False: 本机回环不能被 HTTP(S)_PROXY 劫持
            self._client = httpx.Client(base_url=self.base_url, timeout=self.timeout, trust_env=False)
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _post(self, path: str, body: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        """POST 一个 JSON 请求 → 已校验的响应信封。

        日志只打 path, **绝不打 URL 与 token** (`/v1/request/*` 的 meta.source_url
        里带全部证券代码, 打出来就是泄漏)。
        """
        try:
            resp = self._http().post(
                path,
                json=body,
                headers=self._headers(),
                **({"timeout": timeout} if timeout is not None else {}),
            )
        except httpx.TimeoutException as e:
            raise AxDataClientError(
                f"AxData 请求超时 ({path}, {self.timeout:g}s): 服务可能负载过高"
            ) from e
        except httpx.HTTPError as e:
            raise AxDataClientError(
                f"AxData API 无法连接 ({self.base_url}{path}): {type(e).__name__}. "
                f"请确认 AxData 服务已启动"
            ) from e

        code = resp.status_code
        if code in (401, 403):
            raise AxDataClientError(
                f"AxData 鉴权失败 (HTTP {code}): 请在设置页配置 {API_TOKEN_ENV}"
            )
        if code >= 400:
            raise AxDataClientError(f"AxData 请求失败 (HTTP {code}, {path}): {_detail_of(resp)}")
        try:
            payload = resp.json()
        except ValueError as e:
            raise AxDataClientError(
                f"AxData 返回非 JSON (HTTP {code}, {path}): 疑似被反代/门户页接管"
            ) from e
        if not isinstance(payload, dict):
            raise AxDataClientError(f"AxData 响应结构异常 ({path}): 期望对象, 得到 {type(payload).__name__}")
        if payload.get("success") is False:
            error = payload.get("error")
            message = _detail_of(resp) if not isinstance(error, dict) else str(error.get("message") or error)
            code_txt = error.get("code") if isinstance(error, dict) else None
            raise AxDataClientError(
                f"AxData 请求被拒绝 ({path}{', ' + str(code_txt) if code_txt else ''}): {message}"
            )
        return payload

    # ---- 探针 ----
    def health(self) -> dict[str, Any]:
        """GET /health。**永不抛异常** —— check 探针的唯一依赖。

        返回原始 dict; 失败时返回 `{"status": "down"|"error", ...}` 形态,
        调用方据 `status == "ok"` 判定。
        """
        try:
            resp = self._http().get("/health", timeout=PROBE_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 —— 探针不得抛出任何异常
            logger.debug("AxData /health 探测失败: %s", type(e).__name__)
            return {"status": "down", "error": type(e).__name__}
        if resp.status_code != 200:
            return {"status": "error", "http_status": resp.status_code}
        try:
            payload = resp.json()
        except ValueError:
            return {"status": "error", "detail": "非 JSON 响应"}
        return payload if isinstance(payload, dict) else {"status": "error", "detail": "非对象响应"}

    # ---- 历史查询 ----
    def query(
        self,
        table: str,
        *,
        fields: list[str],
        filters: dict[str, Any] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int | None = PAGE_LIMIT_MAX,
    ) -> tuple[list[dict[str, Any]], int]:
        """单次 `/v1/query` → (rows, meta.count)。

        count 是「本次实际返回行数」, 与 limit 相等即**可能被截断** (见 `query_paged`)。
        `meta.count == 0` 是合法空窗口 (停牌/休市), 返回 ([], 0), 不抛错。

        `limit=None` 表示**不设上限**, 用于「按标的池一次取全」的场景 (如当日
        全市场分钟线)。注意这与 `limit=0` 不同, `limit=0` 在源端非法 (minimum=1)。

        ⚠️ `None` 必须**显式发 `"limit": null`**, 不能省略字段: 源端 Pydantic 模型
        是 `limit: int | None = 1000`, 省略等于吃默认值 1000 行 —— 2026-11-10 实测
        400 只/块只回 1000 行 (375 只), 表面成功、实际大段静默丢数据。
        """
        body: dict[str, Any] = {
            "table": table,
            "fields": list(fields),
            "limit": None if limit is None else int(limit),
        }
        if filters:
            cleaned = _clean_filters(filters)
            if cleaned:
                body["filters"] = cleaned
        if start_date:
            body["start_date"] = start_date
        if end_date:
            body["end_date"] = end_date

        payload = self._post("/v1/query", body)
        rows = payload.get("data")
        if not isinstance(rows, list):
            raise AxDataClientError(
                f"AxData 响应结构异常 (table={table}): data 不是数组, 疑似接口改版"
            )
        meta = payload.get("meta")
        count = meta.get("count") if isinstance(meta, dict) else None
        if not isinstance(count, int):
            count = len(rows)
        logger.debug("AxData query table=%s window=%s~%s rows=%d", table, start_date, end_date, count)
        return rows, count

    @staticmethod
    def _split_window(start: str, end: str) -> tuple[str, str, str, str] | None:
        """日期窗口切半 → (左起, 左止, 右起, 右止); 单日窗口无法再切 → None。"""
        start_d = mapping.to_date(start)
        end_d = mapping.to_date(end)
        if start_d is None or end_d is None or start_d >= end_d:
            return None
        span = (end_d - start_d).days
        mid = start_d + timedelta(days=span // 2)
        return (
            mapping.date_to_vendor(start_d),
            mapping.date_to_vendor(mid),
            mapping.date_to_vendor(mid + timedelta(days=1)),
            mapping.date_to_vendor(end_d),
        )

    def query_paged(
        self,
        table: str,
        *,
        fields: list[str],
        filters: dict[str, Any] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        page_limit: int = PAGE_LIMIT_MAX,
    ) -> Iterator[list[dict[str, Any]]]:
        """按日期窗口自动切分的分页查询, 逐页产出原始行。

        截断判定: `meta.count >= page_limit` → 把窗口切半重新查 (设计 §T-03)。
        窗口切到单日仍截断 → 抛 `AxDataClientError` (无 offset 可用, 静默截断
        会污染 canonical parquet)。无日期窗口的调用 (全表拉取) 一旦截断同样报错。
        """
        limit = max(1, min(int(page_limit), PAGE_LIMIT_MAX))
        queue: list[tuple[str | None, str | None]] = [(start_date, end_date)]
        pages = 0
        while queue:
            cur_start, cur_end = queue.pop(0)
            rows, count = self.query(
                table,
                fields=fields,
                filters=filters,
                start_date=cur_start,
                end_date=cur_end,
                limit=limit,
            )
            pages += 1
            if pages > MAX_PAGES:
                raise AxDataClientError(
                    f"AxData 分页页数超过上限 {MAX_PAGES} (table={table}, 窗口 {cur_start}~{cur_end})"
                )
            truncated = count >= limit
            if truncated:
                halves = (
                    self._split_window(cur_start, cur_end)
                    if cur_start is not None and cur_end is not None
                    else None
                )
                if halves is None:
                    raise AxDataClientError(
                        f"AxData 结果被截断且无法继续分页 (table={table}, 窗口 "
                        f"{cur_start}~{cur_end}, 行数 {count} ≥ 上限 {limit})"
                    )
                left_start, left_end, right_start, right_end = halves
                queue = [(left_start, left_end), (right_start, right_end), *queue]
                logger.debug(
                    "AxData query table=%s 窗口 %s~%s 触顶(%d 行), 切半重查",
                    table, cur_start, cur_end, count,
                )
                continue
            if rows:
                yield rows

    # ---- 临时请求 (实时) ----
    def request_interface_meta(
        self,
        name: str,
        *,
        params: dict[str, Any],
        fields: list[str] | None = None,
        timeout: float | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """`POST /v1/request/{name}` → (rows, meta)。

        meta 里 `empty_codes` 是**显式回报**的取不到行情的代码 (退市/停牌/源端无此码),
        调用方据此告警, 不要把它当成失败, 更不要伪造价。
        """
        body: dict[str, Any] = {"params": dict(params)}
        if fields:
            body["fields"] = list(fields)
        payload = self._post(f"/v1/request/{name}", body, timeout=timeout)
        rows = payload.get("data")
        if rows is None:
            raise AxDataClientError(f"AxData 临时请求 {name} 响应缺 data 字段, 疑似接口改版")
        if not isinstance(rows, list):
            raise AxDataClientError(f"AxData 临时请求 {name} 的 data 不是数组")
        meta = payload.get("meta")
        return rows, meta if isinstance(meta, dict) else {}

    def request_interface(
        self,
        name: str,
        *,
        params: dict[str, Any],
        fields: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """同 `request_interface_meta`, 只返回 rows。"""
        rows, _meta = self.request_interface_meta(name, params=params, fields=fields)
        return rows

    # ---- 生命周期 ----
    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001 —— 关闭失败不影响替换/退出
                logger.debug("AxData client 关闭失败", exc_info=False)
            self._client = None


def build_client(*, for_probe: bool = False) -> AxDataClient:
    """构造客户端。for_probe=True 时用更短的超时 (启动自检不能拖住后端)。"""
    return AxDataClient(timeout=PROBE_TIMEOUT_S if for_probe else DEFAULT_TIMEOUT_S)


__all__ = [
    "API_TOKEN_ENV",
    "BASE_URL_ENV",
    "DEFAULT_BASE_URL",
    "DEFAULT_TIMEOUT_S",
    "MAX_PAGES",
    "PAGE_LIMIT_MAX",
    "PROBE_TIMEOUT_S",
    "SECRETS_FIELD",
    "AxDataClient",
    "AxDataClientError",
    "build_client",
    "get_api_token",
]
