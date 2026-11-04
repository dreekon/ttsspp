"""L-04 A6 数据画像: 真实日期范围 / 交易日计数 / instruments 缓存与失效。

覆盖 ``app/api/data.py`` 的:
  - ``_real_date_range`` — 从 ``date=`` 目录名 / ``year=`` 目录内 date 列取 min/max
  - ``_trading_days_from_partitions`` — 分区计数
  - ``_count_instruments_symbols`` — instruments 标的数 TTL 缓存 (含失败缓存 0)
  - ``invalidate_data_cache`` — 事件失效
  - ``daily_pipeline._invalidate`` 触发 storage 缓存失效 (冻结契约 #6)

参考: ``app/api/data.py:139-194`` (_real_date_range / _trading_days_from_partitions),
      ``:38-41`` / ``:268+`` (_count_instruments_symbols).
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.api import data as data_api


def _mk_date_dir(base: Path, day: str) -> Path:
    d = base / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "part.parquet"
    pl.DataFrame({"date": [date.fromisoformat(day)]}).write_parquet(f)
    return f


def _mk_year_dir(base: Path, year: str, days: list[str]) -> Path:
    d = base / f"year={year}"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "part.parquet"
    pl.DataFrame({"date": [date.fromisoformat(x) for x in days]}).write_parquet(f)
    return f


class _Repo:
    """最小 repo 桩: 记录 execute_one 调用次数并返回可控结果。"""

    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self._result = result
        self._error = error

    def execute_one(self, sql, params=None):
        self.calls.append(sql)
        if self._error is not None:
            raise self._error
        return self._result


# ----------------------------------------------------------------------------
# 1) 真实日期范围
# ----------------------------------------------------------------------------


def test_real_date_range_from_date_dirs(tmp_path: Path) -> None:
    base = tmp_path / "kline_daily"
    for day in ("2026-01-05", "2026-01-20", "2026-02-02"):
        _mk_date_dir(base, day)

    assert data_api._real_date_range(base) == ("2026-01-05", "2026-02-02")


def test_real_date_range_uses_column_not_dirname_for_year_dir(tmp_path: Path) -> None:
    """``year=`` 目录取 date 列实际 min/max, 不得按整年放大到年初/年末。"""
    base = tmp_path / "kline_daily"
    _mk_year_dir(base, "2026", ["2026-12-30", "2026-12-31"])

    rng = data_api._real_date_range(base)
    assert rng is not None
    lo, hi = rng
    # lo 必须是列值 (2026-12-30), 而非按年目录推断出的年初 (2026-01-01)
    assert lo == "2026-12-30", f"lo 被按整年放大: {lo}"
    assert hi == "2026-12-31"


def test_real_date_range_mixes_date_and_year_dirs(tmp_path: Path) -> None:
    base = tmp_path / "kline_daily"
    _mk_date_dir(base, "2025-06-01")
    _mk_year_dir(base, "2026", ["2026-12-30", "2026-12-31"])

    assert data_api._real_date_range(base) == ("2025-06-01", "2026-12-31")


def test_real_date_range_none_when_empty(tmp_path: Path) -> None:
    base = tmp_path / "kline_daily"
    base.mkdir(parents=True)
    assert data_api._real_date_range(base) is None


# ----------------------------------------------------------------------------
# 2) 交易日计数
# ----------------------------------------------------------------------------


def test_trading_days_counts_distinct_partitions(tmp_path: Path) -> None:
    base = tmp_path / "kline_daily"
    for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
        _mk_date_dir(base, day)
    _mk_year_dir(base, "2026", ["2026-02-02", "2026-02-03"])

    # 3 个日分区 + 年分区内 2 个 distinct 交易日 = 5
    assert data_api._trading_days_from_partitions(base) == 5


def test_trading_days_none_when_empty(tmp_path: Path) -> None:
    base = tmp_path / "kline_daily"
    base.mkdir(parents=True)
    assert data_api._trading_days_from_partitions(base) is None


# ----------------------------------------------------------------------------
# 3) instruments 标的数
#   v0.3.30 起表统计改由 DataStatusCache 单线程后台刷新承担, _count_instruments_symbols
#   自身不再持有 TTL 缓存, 因此这里守护「直查 + 异常收敛为 0」的契约,
#   而 TTL / 事件失效 / 失败缓存的行为由第 4 节的 DataStatusCache 测试覆盖。
# ----------------------------------------------------------------------------


def test_instruments_count_reads_from_table(monkeypatch) -> None:
    repo = _Repo(result=(42,))

    assert data_api._count_instruments_symbols(repo) == 42
    assert len(repo.calls) == 1


def test_count_zero_on_error() -> None:
    """表不可读时收敛为 0, 不向上抛 (status 面板必须能返回)。"""
    repo = _Repo(error=RuntimeError("table unavailable"))

    assert data_api._count_instruments_symbols(repo) == 0


def test_count_zero_on_empty_result() -> None:
    assert data_api._count_instruments_symbols(_Repo(result=None)) == 0


# ----------------------------------------------------------------------------
# 4) 失效语义 (冻结契约 #6) —— 由 DataStatusCache 承担
# ----------------------------------------------------------------------------


def _fresh_status_cache(cache_ns):
    """把模块级 _status_cache 换成干净的实例, 避免测试间互相污染。"""
    from app.services.data_status_cache import DataStatusCache

    monkeypatch = cache_ns
    fresh = DataStatusCache({**data_api._TABLE_TTLS, "storage": 60.0, "last_runs": float("inf")})
    monkeypatch.setattr(data_api, "_status_cache", fresh)
    return fresh


def _seed(cache, name: str, value) -> None:
    """直接注入一个「刚刷新过」的键, 模拟后台线程已发布快照。"""
    import time as _time

    with cache._lock:
        cache._values[name] = value
        cache._expires[name] = _time.monotonic() + 600.0


def _loaders(cache) -> dict:
    return dict.fromkeys(cache._ttls, lambda: "recomputed")


def test_full_invalidate_clears_snapshot(monkeypatch) -> None:
    """控制组: table=None 时保留旧快照但标记过期, 下次 snapshot 会重算。"""
    cache = _fresh_status_cache(monkeypatch)
    _seed(cache, "storage", {"sentinel": True})

    data_api.invalidate_data_cache(None)

    snap = cache.snapshot(_loaders(cache), is_busy=lambda: False)
    assert snap["stats_pending"] is True, "全量失效后未标记需重算"
    assert snap["storage"] == {"sentinel": True}, "普通刷新应保留旧快照 (不置 None)"


def test_full_invalidate_can_discard_stale(monkeypatch) -> None:
    """清空数据时显式丢弃旧值, 请求不会看到已不存在的表。"""
    cache = _fresh_status_cache(monkeypatch)
    _seed(cache, "storage", {"sentinel": True})

    data_api.invalidate_data_cache(None, discard_stale=True)

    snap = cache.snapshot(_loaders(cache), is_busy=lambda: False)
    assert snap["storage"] is None


def test_stage_invalidate_clears_storage(monkeypatch) -> None:
    """单 stage 写完 (table 非 None) 也须让 storage 文件扫描统计重算。"""
    from app.jobs import daily_pipeline

    cache = _fresh_status_cache(monkeypatch)
    _seed(cache, "storage", {"sentinel": True})
    _seed(cache, "daily", {"rows": 1})

    daily_pipeline._invalidate("daily")

    stale_keys = {k for k, exp in cache._expires.items()
                  if exp == 0.0}
    assert "storage" in stale_keys, "stage 写完未失效 storage 统计 (冻结契约 #6 未落地)"
    assert "daily" in stale_keys, "_invalidate(table) 未失效目标表"


def test_stage_invalidate_only_touches_target_table(monkeypatch) -> None:
    """回归保护: 单 stage 失效不应牵连其它表 (细粒度语义)。"""
    from app.jobs import daily_pipeline

    cache = _fresh_status_cache(monkeypatch)
    _seed(cache, "daily", {"rows": 1})
    _seed(cache, "minute", {"rows": 999})

    daily_pipeline._invalidate("daily")

    assert cache._expires["daily"] == 0.0
    assert cache._expires["minute"] > 0.0, "无关表被误失效"


def test_invalidate_storage_only_leaves_tables(monkeypatch) -> None:
    cache = _fresh_status_cache(monkeypatch)
    _seed(cache, "storage", {"sentinel": True})
    _seed(cache, "daily", {"rows": 1})

    data_api.invalidate_storage_only()

    assert cache._expires["storage"] == 0.0
    assert cache._expires["daily"] > 0.0
