"""LGDB 日期索引缓存 (`app.services.lgdb_date_index`) 的时效与降级回归。

2026-11-01 修: 三份拷贝的 `_load_daily_index` 都「文件存在就 json.load 直接返回」,
从不看 mtime。索引缺当日键 → 该日被判「不用补」→ ext 表静默断更 4 个交易日。
本测试钉住交付时的四条语义:
  1. mtime 过期 (默认 1 天) → 重建; 未过期 → 复用且不打网络;
  2. 重建成功 → 原子写回缓存 (无 .tmp 残留);
  3. 重建失败 → 降级用旧缓存 + WARNING, 绝不向上抛;
  4. 无缓存/损坏/空索引 → 自行重建, 重建不出结果时返回 {}。

全部走 tmp_path 注入, 不触网, 不碰生产 data/.cache/lgdb_daily_index.json。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import pytest

from app.services.lgdb_date_index import (
    build_index_from_keys,
    load_date_index,
)

LOGGER_NAME = "app.services.lgdb_date_index"
STALE_IDX = {"20200102": ["000001"], "20200103": ["000001"]}
FRESH_KEYS = ["日k:000001:20200102", "日k:600000:20200104"]


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


class _FakeClient:
    """记录调用次数的 httpx.Client 替身; 传 exc 则每次请求都抛。"""

    def __init__(self, keys=None, exc: Exception | None = None):
        self.keys = keys
        self.exc = exc
        self.calls = 0

    def get(self, url, params=None, timeout=None):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return _FakeResponse(self.keys)


def _make_cache(path: Path, idx: dict, age_days: float) -> None:
    """写一份索引缓存并把 mtime 挪到 age_days 天前。"""
    path.write_text(json.dumps(idx), encoding="utf-8")
    ts = time.time() - age_days * 86400
    os.utime(path, (ts, ts))


def _load(cache: Path, client: _FakeClient, max_age_days: int = 1, log=None):
    return load_date_index(
        max_age_days,
        get_client=lambda: client,
        lgdb_url="http://lgdb.test",
        cache_path=cache,
        log=log if log is not None else (lambda *_: None),
    )


def test_stale_cache_triggers_rebuild_and_rewrites_cache(tmp_path):
    cache = tmp_path / "idx.json"
    _make_cache(cache, STALE_IDX, age_days=3)
    client = _FakeClient(keys=FRESH_KEYS)
    logs: list[str] = []

    idx = _load(cache, client, log=logs.append)

    assert client.calls == 1, "过期缓存必须触发一次 LGDB 全表 keys 请求"
    assert "20200104" in idx, "重建结果应包含缓存中没有的新日期"
    assert json.loads(cache.read_text(encoding="utf-8")) == idx, "重建后应写回缓存"
    assert time.time() - cache.stat().st_mtime < 60, "写回后 mtime 应刷新"
    assert not (tmp_path / "idx.json.tmp").exists(), "原子写回不应留下 .tmp"
    assert any("重建" in line for line in logs)


def test_fresh_cache_is_reused_without_network(tmp_path):
    cache = tmp_path / "idx.json"
    _make_cache(cache, STALE_IDX, age_days=0.01)
    client = _FakeClient(exc=AssertionError("新鲜缓存不应触发重建"))
    logs: list[str] = []

    idx = _load(cache, client, log=logs.append)

    assert client.calls == 0
    assert idx == STALE_IDX
    assert any("复用" in line for line in logs)


@pytest.mark.parametrize("age_days, expect_rebuild", [(0.9, False), (1.1, True)])
def test_max_age_boundary(tmp_path, age_days, expect_rebuild):
    cache = tmp_path / "idx.json"
    _make_cache(cache, STALE_IDX, age_days=age_days)
    client = _FakeClient(keys=FRESH_KEYS)

    _load(cache, client)

    assert client.calls == (1 if expect_rebuild else 0)


def test_rebuild_failure_degrades_to_stale_cache_with_warning(tmp_path, caplog):
    cache = tmp_path / "idx.json"
    _make_cache(cache, STALE_IDX, age_days=3)
    client = _FakeClient(exc=ConnectionError("LGDB down"))

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        idx = _load(cache, client)

    assert client.calls == 1
    assert idx == STALE_IDX, "重建失败必须降级用旧缓存, 否则整条回补链断掉"
    assert json.loads(cache.read_text(encoding="utf-8")) == STALE_IDX, "失败不该覆盖缓存"
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("降级" in m for m in warnings), f"缺少降级 WARNING: {warnings}"


def test_missing_cache_and_rebuild_failure_returns_empty_dict(tmp_path, caplog):
    cache = tmp_path / "idx.json"
    client = _FakeClient(exc=ConnectionError("LGDB down"))

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        idx = _load(cache, client)

    assert idx == {}, "无缓存且重建失败应返回空 dict, 由调用方判「本日无标的可补」"
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def test_corrupt_cache_is_rebuilt_even_if_mtime_is_fresh(tmp_path):
    """半个文件 / 非法 JSON 视作不可用 —— 不能带着残缺索引静默跑完。"""
    cache = tmp_path / "idx.json"
    cache.write_text('{"20200102": ["0000', encoding="utf-8")
    client = _FakeClient(keys=FRESH_KEYS)

    idx = _load(cache, client)

    assert client.calls == 1
    assert "20200104" in idx


def test_empty_rebuild_result_is_not_cached(tmp_path):
    cache = tmp_path / "idx.json"
    client = _FakeClient(keys=[])

    assert _load(cache, client) == {}
    assert not cache.exists(), "重建结果为空时不应写出空缓存"


def test_build_index_from_keys_groups_by_date():
    keys = ["日k:000001:20200102", "日k:600000:20200102", "junk", 123, "日k:x"]
    assert build_index_from_keys(keys) == {"20200102": ["000001", "600000"]}
    assert build_index_from_keys(None) == {}
