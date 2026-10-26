"""LGDB 日期索引缓存 (date → [code]) 的过期判定。

背景 (2026-10-26 事故)：
  `data/.cache/lgdb_daily_index.json` 是 `lgdb_daily_ext_backfill` 某次运行
  dump 的一次性快照，`json.dump` 后**永不刷新**。`lgdb_backfill_lof_etf.run()`
  用它反查「哪些 (code,date) 需要补」，索引里没有的日期一律被判为「不需要补」，
  于是 2026-10-22 的 366 只 ETF/LOF 日K 静默漏补（1699 vs 应有 1971）。

  本次实测：缓存停在 20261021（mtime 10-21 23:31），10-22/10-23 都是 0 个代码。

修法：load_index() 加 mtime 过期判定 —— 超过 max_age_days 天就重建。

  ⚠️ 刻意**不**用「缓存最新日 < 本地最新分区」当判据：`kline_etf_daily` 的当日
  分区是盘中由分钟聚合写入的（intraday_persist._aggregate_minute_to_daily），
  而 LGDB 当日日K 盘后才入库 —— 两者天然差一天，用它判定会导致每次运行都重建
  （36s / 1994 万 key）。本文件最后一个用例锁住这个取舍。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from app.services import lgdb_backfill_lof_etf as m


def _make_cache(tmp_path: Path, content: dict, age_days: float = 0.0) -> Path:
    cache = tmp_path / "lgdb_daily_index.json"
    cache.write_text(json.dumps(content), encoding="utf-8")
    if age_days:
        old = time.time() - age_days * 86400
        os.utime(cache, (old, old))
    return cache


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._p


def _patch_client(monkeypatch, payload):
    calls = {"n": 0}

    class _Client:
        def get(self, *a, **k):
            calls["n"] += 1
            return _Resp(payload)

    monkeypatch.setattr(m, "_client", lambda: _Client())
    return calls


def test_fresh_cache_is_reused_without_rebuild(tmp_path, monkeypatch, capsys):
    """mtime 在一天内的缓存直接复用，不触发 LGDB 全表 keys 重建。"""
    cache = _make_cache(tmp_path, {"20261022": ["501225"]}, age_days=0)
    monkeypatch.setattr(m, "_index_cache_path", lambda: cache)
    calls = _patch_client(monkeypatch, [])

    idx = m.load_index()

    assert idx == {"20261022": ["501225"]}
    assert calls["n"] == 0, "新鲜缓存不得重建"
    assert "复用日期索引缓存" in capsys.readouterr().out


def test_stale_cache_triggers_rebuild(tmp_path, monkeypatch, capsys):
    """mtime 超过 max_age_days 的缓存必须重建，否则新日期永远补不到。"""
    cache = _make_cache(tmp_path, {"20261021": ["600519"]}, age_days=3)
    monkeypatch.setattr(m, "_index_cache_path", lambda: cache)
    calls = _patch_client(
        monkeypatch, ["日k:501225:20261022", "日k:600519:20261021"]
    )
    # 原子写回的临时文件落在同一目录
    monkeypatch.setattr(
        Path, "with_suffix", lambda self, suf: cache.with_name(cache.name + suf), raising=False
    )

    idx = m.load_index()

    assert calls["n"] == 1, "过期缓存必须重建一次"
    assert idx.get("20261022") == ["501225"], "重建后必须含新日期"
    out = capsys.readouterr().out
    assert "重建" in out


def test_corrupt_cache_triggers_rebuild(tmp_path, monkeypatch):
    """缓存 JSON 损坏 → 重建而不是抛异常终止回补。"""
    cache = tmp_path / "lgdb_daily_index.json"
    cache.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(m, "_index_cache_path", lambda: cache)
    calls = _patch_client(monkeypatch, ["日k:600519:20261021"])

    idx = m.load_index()

    assert calls["n"] == 1
    assert idx == {"20261021": ["600519"]}


def test_missing_cache_triggers_rebuild(tmp_path, monkeypatch):
    """缓存不存在 → 直接构建（原实现是 SystemExit，会让盘后任务整体失败）。"""
    monkeypatch.setattr(m, "_index_cache_path", lambda: None)
    calls = _patch_client(monkeypatch, ["日k:600519:20261021"])

    idx = m.load_index()

    assert calls["n"] == 1
    assert idx == {"20261021": ["600519"]}


def test_local_partition_not_used_as_staleness_judge(tmp_path, monkeypatch):
    """本地分区比缓存新**不**触发重建 —— 当日分区是盘中聚合的，与 LGDB 天然差一天。

    这是本修复的关键取舍：若用「缓存最新日 < 本地最新分区」判定，每次运行都会
    重建（36s）。mtime 判定已足够。
    """
    # 缓存最新日 20261023，但本地 kline_etf_daily 已有 20261026 分区（盘中聚合）
    cache = _make_cache(tmp_path, {"20261023": ["600519"]}, age_days=0)
    monkeypatch.setattr(m, "_index_cache_path", lambda: cache)
    calls = _patch_client(monkeypatch, ["日k:501225:20261026"])

    idx = m.load_index()

    assert calls["n"] == 0, "本地分区更新不得触发重建"
    assert idx == {"20261023": ["600519"]}


def test_empty_keys_response_raises(tmp_path, monkeypatch):
    """LGDB keys 返回空 → 明确报错，不写空缓存覆盖原文件。"""
    cache = _make_cache(tmp_path, {"20261021": ["600519"]}, age_days=3)
    monkeypatch.setattr(m, "_index_cache_path", lambda: cache)
    _patch_client(monkeypatch, [])

    with pytest.raises(SystemExit):
        m.load_index()
