"""LGDB 取数重试口径（M13）：空 body 成簇，必须长退避而不是短重试。"""

from __future__ import annotations

import pytest

from app.services import lgdb_fetch


class _Resp:
    def __init__(self, text: str = "", payload=None) -> None:
        self.text = text if text else ("json" if payload is not None else "")
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Client:
    """按顺序返回预设响应，并记录请求参数。"""

    def __init__(self, responses: list[_Resp]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        return self._responses.pop(0)


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(lgdb_fetch.time, "sleep", lambda s: recorded.append(s))
    return recorded


def test_empty_body_uses_long_backoff_then_succeeds(sleeps):
    client = _Client([_Resp(""), _Resp(payload=[{"a": 1}])])

    out = lgdb_fetch.keys(client, "日k")

    assert out == [{"a": 1}]
    assert sleeps == [lgdb_fetch.EMPTY_BODY_BACKOFF[0]]
    assert client.calls[0]["params"] == {"cmd": "keys", "t": "日k", "json": "1"}


def test_clustered_empty_body_exhausts_attempts(sleeps):
    client = _Client([_Resp(""), _Resp(""), _Resp("")])

    assert lgdb_fetch.keys(client, "日k") is None
    assert sleeps == list(lgdb_fetch.EMPTY_BODY_BACKOFF[:2])
    assert len(client.calls) == 3


def test_unexpected_payload_is_retried_with_short_backoff(sleeps):
    client = _Client([_Resp(payload=[]), _Resp(payload=[{"ok": 1}])])

    assert lgdb_fetch.keys(client, "日k") == [{"ok": 1}]
    assert sleeps == [lgdb_fetch.ERROR_BACKOFF[0]]


def test_get_unwraps_single_element_list(sleeps):
    client = _Client([_Resp(payload=[{"date": "2026-11-05"}])])

    assert lgdb_fetch.get(client, "日k:600519:20261105") == {"date": "2026-11-05"}
    assert client.calls[0]["params"]["cmd"] == "get"


def test_get_returns_none_on_scalar_payload(sleeps):
    client = _Client([_Resp(payload=42), _Resp(payload=42), _Resp(payload=42)])

    assert lgdb_fetch.get(client, "日k:600519:20261105") is None
    assert len(client.calls) == 3


def test_vals_returns_rows(sleeps):
    client = _Client([_Resp(payload=[{"date": "20261105", "close": 10.0}])])

    rows = lgdb_fetch.vals(client, "日k:600519:*")

    assert rows == [{"date": "20261105", "close": 10.0}]
    assert client.calls[0]["params"] == {"cmd": "vals", "t": "日k:600519:*", "json": "1"}
