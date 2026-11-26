"""index_class: axdata bond 名单读取、TTL 缓存、软失败与 asset_type 落值。"""
from __future__ import annotations

import polars as pl
import pytest

from app.plugins.axdata import client as axdata_client
from app.services import index_class


class _FakeClient:
    def __init__(self, rows, exc: Exception | None = None) -> None:
        self.rows = rows
        self.exc = exc
        self.calls: list[dict] = []
        self.closed = 0

    def query(self, table, **kwargs):
        self.calls.append({"table": table, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.rows, len(self.rows)

    def close(self) -> None:
        self.closed += 1


@pytest.fixture(autouse=True)
def _reset_cache():
    index_class.invalidate_cache()
    yield
    index_class.invalidate_cache()


def _patch(monkeypatch, client):
    monkeypatch.setattr(axdata_client, "build_client", lambda *, for_probe=False: client)
    return client


def test_bond_symbols_parses_and_filters_blank(monkeypatch):
    client = _patch(monkeypatch, _FakeClient([
        {"instrument_id": "000012.SH"},
        {"instrument_id": " 399413.SZ "},
        {"instrument_id": None},
        {"instrument_id": ""},
        {},
    ]))
    assert index_class.bond_symbols() == frozenset({"000012.SH", "399413.SZ"})
    # for_probe 短超时 + 显式 limit=None + asset_type 过滤
    call = client.calls[0]
    assert call["table"] == "index_basic_exchange"
    assert call["filters"] == {"asset_type": "bond"}
    assert call["fields"] == ["instrument_id"]
    assert client.closed == 1


def test_bond_symbols_ttl_cache_hits_once(monkeypatch):
    client = _patch(monkeypatch, _FakeClient([{"instrument_id": "000012.SH"}]))
    first = index_class.bond_symbols()
    second = index_class.bond_symbols()
    assert first == second == frozenset({"000012.SH"})
    assert len(client.calls) == 1


def test_invalidate_cache_forces_refetch(monkeypatch):
    client = _patch(monkeypatch, _FakeClient([{"instrument_id": "000012.SH"}]))
    index_class.bond_symbols()
    index_class.invalidate_cache()
    index_class.bond_symbols()
    assert len(client.calls) == 2


def test_bond_symbols_soft_failure_returns_empty(monkeypatch):
    def _boom(*, for_probe=False):
        raise RuntimeError("axdata down")

    monkeypatch.setattr(axdata_client, "build_client", _boom)
    assert index_class.bond_symbols() == frozenset()


def test_bond_symbols_query_error_soft_failure_cached(monkeypatch):
    client = _patch(monkeypatch, _FakeClient([], exc=RuntimeError("boom")))
    assert index_class.bond_symbols() == frozenset()
    # 空集也进缓存, TTL 内不再重试
    assert index_class.bond_symbols() == frozenset()
    assert len(client.calls) == 1
    assert client.closed == 1


def test_apply_asset_type_empty_bonds_all_equity():
    frame = pl.DataFrame({"symbol": ["000012.SH", "399413.SZ"]})
    out = index_class.apply_asset_type(frame, bonds=frozenset())
    assert out["asset_type"].to_list() == ["equity", "equity"]
    assert out.height == frame.height


def test_apply_asset_type_maps_hits_and_misses():
    frame = pl.DataFrame({"symbol": ["000012.SH", "399413.SZ"]})
    out = index_class.apply_asset_type(frame, bonds={"000012.SH"})
    mapping = dict(zip(out["symbol"].to_list(), out["asset_type"].to_list(), strict=True))
    assert mapping == {"000012.SH": "bond", "399413.SZ": "equity"}


def test_apply_asset_type_uses_bond_symbols_when_none(monkeypatch):
    _patch(monkeypatch, _FakeClient([{"instrument_id": "000012.SH"}]))
    out = index_class.apply_asset_type(pl.DataFrame({"symbol": ["000012.SH", "399001.SZ"]}))
    mapping = dict(zip(out["symbol"].to_list(), out["asset_type"].to_list(), strict=True))
    assert mapping == {"000012.SH": "bond", "399001.SZ": "equity"}
