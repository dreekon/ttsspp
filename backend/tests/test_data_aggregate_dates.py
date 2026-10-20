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
# 3) instruments 标的数缓存
# ----------------------------------------------------------------------------


def test_instruments_count_cached_within_ttl(monkeypatch) -> None:
    monkeypatch.setattr(data_api, "_instruments_count_cache", None)
    monkeypatch.setattr(data_api, "_instruments_count_ts", 0.0)
    repo = _Repo(result=(42,))

    a = data_api._count_instruments_symbols(repo)
    b = data_api._count_instruments_symbols(repo)

    assert a == b == 42
    assert len(repo.calls) == 1, f"TTL 内重复打表, 实际查询 {len(repo.calls)} 次"


def test_invalidate_instruments_clears_count(monkeypatch) -> None:
    monkeypatch.setattr(data_api, "_instruments_count_cache", None)
    monkeypatch.setattr(data_api, "_instruments_count_ts", 0.0)
    repo = _Repo(result=(42,))

    assert data_api._count_instruments_symbols(repo) == 42
    assert len(repo.calls) == 1

    data_api.invalidate_data_cache("instruments")
    assert data_api._instruments_count_cache is None, "instruments 计数缓存未失效"

    assert data_api._count_instruments_symbols(repo) == 42
    assert len(repo.calls) == 2, "失效后未重新打表"


def test_count_zero_cached_on_error(monkeypatch) -> None:
    """显式权衡: 查询失败把 0 写缓存 300s, 防 miss 风暴。"""
    monkeypatch.setattr(data_api, "_instruments_count_cache", None)
    monkeypatch.setattr(data_api, "_instruments_count_ts", 0.0)
    repo = _Repo(error=RuntimeError("table unavailable"))

    assert data_api._count_instruments_symbols(repo) == 0
    assert data_api._instruments_count_cache == 0, "失败未缓存 0"

    # TTL 内第二次直接吃缓存, 不再打表
    assert data_api._count_instruments_symbols(repo) == 0
    assert len(repo.calls) == 1, "失败缓存未生效, 反复打表"


# ----------------------------------------------------------------------------
# 4) stage 失效 storage 缓存 (冻结契约 #6)
# ----------------------------------------------------------------------------


def test_full_invalidate_clears_storage_cache(monkeypatch) -> None:
    """控制组: table=None 时本就清 storage (既有行为)。"""
    monkeypatch.setattr(data_api, "_storage_cache", {"sentinel": True})
    monkeypatch.setattr(data_api, "_storage_cache_ts", 123.0)

    data_api.invalidate_data_cache(None)

    assert data_api._storage_cache is None
    assert data_api._storage_cache_ts == 0.0


def test_stage_invalidate_clears_storage_cache(monkeypatch) -> None:
    """单 stage 写完 (table 非 None) 也应清掉 storage 文件扫描缓存。"""
    from app.jobs import daily_pipeline

    monkeypatch.setattr(data_api, "_storage_cache", {"sentinel": True})
    monkeypatch.setattr(data_api, "_storage_cache_ts", 123.0)

    daily_pipeline._invalidate("daily")

    assert data_api._storage_cache is None, (
        "stage 写完未清 storage 缓存 (冻结契约 #6 未落地)"
    )


def test_stage_invalidate_still_clears_table_cache(monkeypatch) -> None:
    """回归保护: _invalidate(table) 仍须清掉目标表级 aggregate 缓存。"""
    from app.jobs import daily_pipeline

    monkeypatch.setitem(data_api._table_cache, "daily", {"rows": 1})
    monkeypatch.setitem(data_api._table_cache_ts, "daily", 999.0)

    daily_pipeline._invalidate("daily")

    assert data_api._table_cache["daily"] is None
    assert data_api._table_cache_ts["daily"] == 0.0
