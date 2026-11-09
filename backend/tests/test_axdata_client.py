"""AxData HTTP 客户端契约测试 (纯离线, httpx.MockTransport 假服务)。

覆盖 `docs/plugin-development.md` §错误语义 与设计 §4.3:

| AxData 表现 | 期望 |
| --- | --- |
| 5xx / 404 + detail / 连接失败 / 超时 / 401 | 抛 `ProviderRequestError`(AC-8: 绝不当成空数据) |
| 200 + `meta.count == 0` | `([], 0)` 合法空窗口, 不抛 |
| 200 + `success != true` / `data` 非数组 | 抛 + 结构异常语义 |
| `limit` 被截断 (`count == limit`) | 自动切窗续取; 单日仍截断则抛 (无 offset 可用) |
"""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.data_providers.base import ProviderRequestError
from app.plugins.axdata import mapping
from app.plugins.axdata.client import PAGE_LIMIT_MAX, AxDataClient, AxDataClientError

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"
BASE_URL = "http://axdata.test"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _client(handler, *, token: str | None = None) -> AxDataClient:
    """构造注入了假传输层的客户端 (不打真实网络)。"""
    client = AxDataClient(base_url=BASE_URL, token=token, timeout=3.0)
    client._client = httpx.Client(
        base_url=BASE_URL, transport=httpx.MockTransport(handler), trust_env=False,
    )
    return client


def _json_response(payload: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


# ---------------------------------------------------------------- 失败归一
def test_client_errors_502_raises_provider_error() -> None:
    """T-01 验收③: 5xx 必须抛 ProviderRequestError, 不得返回空表。"""
    client = _client(lambda request: _json_response(_load("error_502.json"), 502))
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("daily", fields=["ts_code"], limit=1)
    assert "500" in str(excinfo.value) or "Internal Server Error" in str(excinfo.value)
    assert isinstance(excinfo.value, AxDataClientError)


def test_client_errors_unknown_table_404_carries_detail() -> None:
    """未知表是 404 + `{"detail": ...}`, 不是 `{success:false}` 信封 —— 必须分流成抛错。"""
    client = _client(lambda request: _json_response(_load("error_unknown_table.json"), 404))
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("nope", fields=["ts_code"], limit=1)
    assert "Unknown AxData table" in str(excinfo.value)


def test_client_errors_unauthorized_mentions_token_env() -> None:
    client = _client(lambda request: httpx.Response(401, json={"detail": "invalid token"}))
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("daily", fields=["ts_code"], limit=1)
    assert "AXDATA_API_TOKEN" in str(excinfo.value)


def test_client_errors_connect_failure_is_explicit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = _client(handler)
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("daily", fields=["ts_code"], limit=1)
    assert "无法连接" in str(excinfo.value)


def test_client_errors_timeout_is_explicit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    client = _client(handler)
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("daily", fields=["ts_code"], limit=1)
    assert "超时" in str(excinfo.value)


def test_client_success_false_envelope_raises() -> None:
    payload = {
        "success": False,
        "error": {"code": "SOURCE_REQUEST_VALIDATION_ERROR", "message": "Unknown param(s): codes"},
        "data": None,
    }
    client = _client(lambda request: _json_response(payload))
    with pytest.raises(ProviderRequestError) as excinfo:
        client.request_interface("tencent_realtime_snapshot", params={"codes": ["000001.SZ"]})
    assert "SOURCE_REQUEST_VALIDATION_ERROR" in str(excinfo.value)


def test_client_data_not_a_list_raises() -> None:
    client = _client(lambda request: _json_response({"success": True, "data": {"oops": 1}}))
    with pytest.raises(ProviderRequestError) as excinfo:
        client.query("daily", fields=["ts_code"], limit=1)
    assert "结构异常" in str(excinfo.value)


# ---------------------------------------------------------------- 合法路径
def test_client_empty_window_is_not_an_error() -> None:
    """`meta.count == 0` 是合法空窗口 (停牌/休市), 必须返回空而不是抛错。"""
    payload = _load("query_empty.json")
    assert payload["meta"]["count"] == 0
    client = _client(lambda request: _json_response(payload))
    rows, count = client.query(
        "daily", fields=["ts_code", "trade_date"], filters={"ts_code": "000001.SZ"},
        start_date="19900101", end_date="19900110", limit=5,
    )
    assert rows == []
    assert count == 0


def test_client_query_returns_rows_and_count_from_fixture() -> None:
    payload = _load("query_daily.json")
    client = _client(lambda request: _json_response(payload))
    rows, count = client.query(
        "daily", fields=["ts_code", "trade_date"], filters={"ts_code": "000001.SZ"},
        start_date="20261102", end_date="20261106", limit=10,
    )
    assert count == len(payload["data"]) == 5
    assert rows[0]["trade_date"] == "20261102"
    assert rows[-1]["trade_date"] == "20261106"


def test_client_query_sends_window_and_filters() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return _json_response(_load("query_empty.json"))

    client = _client(handler)
    client.query(
        "daily", fields=["ts_code"], filters={"ts_code": ["000001.SZ", None]},
        start_date="20261102", end_date="20261106", limit=7,
    )
    assert seen["table"] == "daily"
    assert seen["start_date"] == "20261102"
    assert seen["end_date"] == "20261106"
    assert seen["limit"] == 7
    # None 过滤器必须被剔除, 否则 AxData 会当成「等于 null」的精确匹配
    assert seen["filters"] == {"ts_code": ["000001.SZ"]}


def test_client_bearer_token_header() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return _json_response(_load("query_empty.json"))

    client = _client(handler, token="secret-token")
    client.query("daily", fields=["ts_code"], limit=1)
    assert seen["authorization"] == "Bearer secret-token"


def test_client_request_interface_meta_reports_empty_codes() -> None:
    payload = _load("request_tencent.json")
    client = _client(lambda request: _json_response(payload))
    rows, meta = client.request_interface_meta(
        "tencent_realtime_snapshot", params={"code": ["000001.SZ"]},
    )
    assert len(rows) == len(payload["data"])
    assert "empty_codes" in meta


# ---------------------------------------------------------------- 分页切窗
def _window_handler(calls: list[tuple[str, str]]) -> callable:
    """按窗口天数造行; limit 触及即模拟「被截断」。"""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        start = mapping.to_date(body["start_date"])
        end = mapping.to_date(body["end_date"])
        calls.append((body["start_date"], body["end_date"]))
        days = (end - start).days + 1
        rows = [
            {"ts_code": "000001.SZ", "trade_date": mapping.date_to_vendor(start + timedelta(days=i))}
            for i in range(days)
        ]
        limit = int(body["limit"])
        return _json_response({
            "success": True,
            "data": rows[:limit],
            "meta": {"table": "daily", "count": min(len(rows), limit)},
        })

    return handler


def test_client_query_paged_splits_window_on_truncation() -> None:
    calls: list[tuple[str, str]] = []
    client = _client(_window_handler(calls))
    pages = list(client.query_paged(
        "daily", fields=["ts_code", "trade_date"], start_date="20261102", end_date="20261105",
        page_limit=2,
    ))
    dates = [row["trade_date"] for page in pages for row in page]
    # 4 个自然日被切成 1 天窗口后各返回 1 行 → 数据一行不丢
    assert dates == ["20261102", "20261103", "20261104", "20261105"]
    assert len(calls) > 1, "触顶后必须切窗重查"


def test_client_query_paged_single_day_truncation_raises() -> None:
    """单日窗口仍截断 → 无 offset 可用, 必须抛错而不是静默少数据。"""
    calls: list[tuple[str, str]] = []
    client = _client(_window_handler(calls))
    with pytest.raises(ProviderRequestError) as excinfo:
        list(client.query_paged(
            "daily", fields=["ts_code"], start_date="20261106", end_date="20261106", page_limit=1,
        ))
    assert "截断" in str(excinfo.value)


def test_client_query_paged_does_not_split_when_under_limit() -> None:
    calls: list[tuple[str, str]] = []
    client = _client(_window_handler(calls))
    pages = list(client.query_paged(
        "daily", fields=["ts_code"], start_date="20261102", end_date="20261106", page_limit=100,
    ))
    assert len(calls) == 1
    assert sum(len(page) for page in pages) == 5


# ---------------------------------------------------------------- 探针
def test_client_health_never_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = _client(handler)
    health = client.health()
    assert health["status"] == "down"


def test_client_health_returns_payload() -> None:
    client = _client(lambda request: _json_response({"status": "ok", "service": "axdata-api"}))
    assert client.health()["status"] == "ok"


def test_page_limit_constant_matches_server_maximum() -> None:
    """/v1/query 的 limit 上限实测为 100000 (openapi QueryRequest.limit.maximum)。"""
    assert PAGE_LIMIT_MAX == 100_000


# ---------------------------------------------------------------- 地址解析
def test_base_url_env_override(monkeypatch) -> None:
    """AXDATA_API_BASE 必须真的生效 (否则停服演练/跨机部署会静默打错地址)。"""
    monkeypatch.setenv("AXDATA_API_BASE", "http://127.0.0.1:8699")
    assert AxDataClient().base_url == "http://127.0.0.1:8699"


def test_explicit_base_url_wins_over_env(monkeypatch) -> None:
    monkeypatch.setenv("AXDATA_API_BASE", "http://127.0.0.1:8699")
    assert AxDataClient(base_url="http://127.0.0.1:8666/").base_url == "http://127.0.0.1:8666"
