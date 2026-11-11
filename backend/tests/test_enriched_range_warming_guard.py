"""get_enriched_range 的预热守卫测试 — 冷缓存不得在请求线程里同步全量重算。

冷缓存时 (含预热中) 请求线程进入 get_enriched_range 应返回 None (缓存不覆盖
语义), 由后台预热补齐; 不能在请求线程里跑 300 天全量重算 (实测 18.1~18.4s、
峰值 4.3GB)。与 get_enriched_latest 守卫对齐。
"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.tickflow.repository import KlineRepository


def _bare_repo() -> KlineRepository:
    """跳过 __init__ (避免 DataStore/目录依赖), 只装配守卫涉及的属性。"""
    repo = KlineRepository.__new__(KlineRepository)
    repo._enriched_history_cache = None
    repo._enriched_warming = True
    return repo


def test_get_enriched_range_returns_none_while_warming():
    repo = _bare_repo()
    refresh_calls: list[int] = []

    def _spy_refresh():
        refresh_calls.append(1)

    repo._refresh_enriched = _spy_refresh  # type: ignore[method-assign]

    result = repo.get_enriched_range(date(2026, 1, 1), date(2026, 8, 14))

    assert result is None
    assert refresh_calls == [], "预热期间不得触发 _refresh_enriched"


def test_get_enriched_range_returns_none_and_kicks_warmup_when_cold():
    """冷缓存: 返回 None 并只发起一次后台预热, 绝不同步重算。"""
    repo = _bare_repo()
    repo._enriched_warming = False
    refresh_calls: list[int] = []
    warmup_calls: list[int] = []

    def _spy_refresh():
        refresh_calls.append(1)

    def _spy_warmup():
        warmup_calls.append(1)
        repo._enriched_warming = True

    repo._refresh_enriched = _spy_refresh  # type: ignore[method-assign]
    repo._start_enriched_warmup = _spy_warmup  # type: ignore[method-assign]

    result = repo.get_enriched_range(date(2026, 1, 1), date(2026, 8, 14))

    assert result is None
    assert refresh_calls == [], "冷缓存不得在请求线程同步重算"
    assert warmup_calls == [1], "冷缓存应发起一次后台预热"


def test_get_enriched_range_does_not_restart_warmup_while_warming():
    """预热已在进行: 不再重复起线程。"""
    repo = _bare_repo()
    warmup_calls: list[int] = []
    repo._start_enriched_warmup = lambda: warmup_calls.append(1)  # type: ignore[method-assign]

    assert repo.get_enriched_range(date(2026, 1, 1), date(2026, 8, 14)) is None
    assert warmup_calls == []


@pytest.mark.parametrize("symbols", [None, ["600000.SH"], ["missing"], []])
def test_range_projects_before_filter_and_preserves_empty_schema(monkeypatch, symbols):
    repo = _bare_repo()
    cache = pl.DataFrame({
        "symbol": ["600000.SH", "600001.SH"],
        "date": [date(2026, 1, 1), date(2026, 1, 2)],
        "close": [10.0, 11.0], "unused": [100.0, 200.0],
    })
    repo._enriched_history_cache = cache
    original_filter = pl.DataFrame.filter

    def narrow_filter(frame, *args, **kwargs):
        assert "unused" not in frame.columns
        return original_filter(frame, *args, **kwargs)

    monkeypatch.setattr(pl.DataFrame, "filter", narrow_filter)
    result = repo.get_enriched_range(date(2026, 1, 1), date(2026, 1, 2), symbols, ["close", "absent"])
    assert result is not None
    if symbols is not None and "600000.SH" not in symbols:
        assert result.is_empty()
        assert result.schema == cache.schema
    else:
        assert result.columns == ["symbol", "date", "close"]
        assert result.height == (2 if symbols is None else 1)


def test_range_duplicate_columns_keep_legacy_empty_behavior():
    repo = _bare_repo()
    cache = pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2026, 1, 1)], "close": [10.0]})
    repo._enriched_history_cache = cache
    empty = repo.get_enriched_range(date(2026, 1, 1), date(2026, 1, 1), [], ["close", "close"])
    assert empty.schema == cache.schema
    with pytest.raises(pl.exceptions.DuplicateError):
        repo.get_enriched_range(date(2026, 1, 1), date(2026, 1, 1), None, ["close", "close"])
