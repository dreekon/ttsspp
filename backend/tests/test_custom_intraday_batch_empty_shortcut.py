"""自定义数据源 (YAML) 全量分钟修复轮 — 上游当日无数据时必须快速短路。

背景 (2026-10-26 实测)：
  `full_minute` 路由到 LGDB, 而 LGDB 的当日分钟K **盘后才入库** (盘中查
  `分钟k:600519:<今天>*` 恒 0 条)。`get_intraday_batch` 原本无条件遍历全市场:
  5889 只 / batch=20 = 295 批, 每批受 `rpm=60` 限速 → 单轮跑满 ~295s 才返回空帧。

  日志证据 (每 5 分钟一轮, 全天不停):
    全量分钟[全天修复] 本轮返回空数据: 1 请求, 取数 294995ms
    全量分钟[全天修复] 本轮返回空数据: 1 请求, 取数 295517ms

  修法: 先探一个标的, 当日窗口确实没数据就直接返回空帧。单轮 295s → 0.01s。

本测试锁死三件事：
  1. 探针为空 → **不发全市场请求**（这是修复的核心收益）
  2. 探针有数据 → 正常走全量拉取（不能把真实数据误杀）
  3. 探针自身异常 → 按「有数据」处理，不能因为探针失败丢掉整轮
"""
from __future__ import annotations

import pytest

from app.data_providers.custom import provider as provider_module
from app.data_providers.custom.config import CustomSourceConfig, DatasetConfig

_MINUTE_FIELDS = ("symbol", "datetime", "open", "high", "low", "close", "volume", "amount")


def _make_provider() -> provider_module.GenericHTTPProvider:
    return provider_module.GenericHTTPProvider(CustomSourceConfig(
        name="test_source",
        display_name="Test Source",
        datasets={"full_minute": DatasetConfig(
            url="https://example.test/full_minute",
            batch=20,
            field_map={name: name for name in _MINUTE_FIELDS},
        )},
    ))


def _row(symbol: str, dt: str) -> dict:
    return {
        "symbol": symbol, "datetime": dt, "open": 1.0, "high": 1.0,
        "low": 1.0, "close": 1.0, "volume": 100.0, "amount": 100.0,
    }


SYMBOLS = [f"60000{i}.SH" for i in range(5)]


def test_probe_empty_short_circuits_without_full_sweep(monkeypatch):
    """上游当日无数据 → 只发 1 次探针请求，不做全市场遍历。"""
    provider = _make_provider()
    calls: list[list[str]] = []

    def request_rows(cfg, **kwargs):
        calls.append(list(kwargs.get("symbols") or []))
        return []          # 探针和全量都返回空（模拟盘中 LGDB）

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        df = provider.get_intraday_batch(SYMBOLS)
    finally:
        provider.close()

    assert df.is_empty()
    assert len(calls) == 1, f"应只发探针 1 次请求，实际 {len(calls)} 次"
    assert calls[0] == [SYMBOLS[0]], "探针只应查第一个标的"
    assert set(df.columns) >= set(_MINUTE_FIELDS), "空帧仍须带完整 schema"


def test_probe_has_data_runs_full_sweep(monkeypatch):
    """探针有数据 → 必须继续走全市场拉取，不能误杀真实数据。"""
    provider = _make_provider()
    calls: list[list[str]] = []

    def request_rows(cfg, **kwargs):
        chunk = list(kwargs.get("symbols") or [])
        calls.append(chunk)
        return [_row(s, "2026-10-23T09:30:00") for s in chunk]

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        df = provider.get_intraday_batch(SYMBOLS)
    finally:
        provider.close()

    # 1 次探针 + 全市场分块（batch 未生效于 _request_rows 层时至少再调一次）
    assert len(calls) >= 2, "探针有数据时必须继续全量拉取"
    assert df.height >= len(SYMBOLS)


def test_probe_exception_treated_as_has_data(monkeypatch):
    """探针自身抛异常 → 按「有数据」处理，整轮照常拉取（不丢真实数据）。"""
    provider = _make_provider()
    state = {"n": 0}

    def request_rows(cfg, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            raise RuntimeError("probe boom")
        chunk = list(kwargs.get("symbols") or [])
        return [_row(s, "2026-10-23T09:30:00") for s in chunk]

    monkeypatch.setattr(provider, "_request_rows", request_rows)
    try:
        df = provider.get_intraday_batch(SYMBOLS)
    finally:
        provider.close()

    assert state["n"] >= 2, "探针失败后仍应继续全量拉取"
    assert not df.is_empty()


def test_empty_symbols_skips_probe(monkeypatch):
    """空标的池不探测、不发请求。"""
    provider = _make_provider()
    calls: list = []
    monkeypatch.setattr(provider, "_request_rows", lambda cfg, **kw: calls.append(kw) or [])
    try:
        df = provider.get_intraday_batch([])
    finally:
        provider.close()

    assert df.is_empty()
    assert calls == []


@pytest.mark.parametrize("probe_result", [True, False])
def test_has_intraday_rows_returns_bool(monkeypatch, probe_result):
    """_has_intraday_rows 如实反映上游是否返回行。"""
    from datetime import datetime

    provider = _make_provider()
    rows = [_row("600000.SH", "2026-10-23T09:30:00")] if probe_result else []
    monkeypatch.setattr(provider, "_request_rows", lambda cfg, **kw: rows)
    try:
        got = provider._has_intraday_rows(
            "full_minute", "600000.SH",
            datetime(2026, 10, 23), datetime(2026, 10, 23, 23, 59),
        )
    finally:
        provider.close()
    assert got is probe_result
