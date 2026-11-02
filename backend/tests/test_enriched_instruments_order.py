"""L-06 A9 冷启动顺序保险: instruments 必须先于 enriched 加载。

``KlineRepository._refresh_enriched_impl`` 在 enriched 解析前有一道保险 ——
``_instruments_cache is None`` 时先 ``_refresh_instruments()``, 否则后续
JOIN 会跳过 ``name`` 列, 导致选股/回测的 name 全 null (冻结契约见
``repository.py:574-576``)。

覆盖:
  - ``_refresh_enriched`` 先加载 instruments, 结果 name 列非全 null
  - JOIN 补上 name / total_shares / float_shares
  - ETF name 回退 JOIN 用 coalesce 补齐 (enriched 含 ETF 但 stock 维表无)
  - ETF name 回退 JOIN 异常被吞且记 warning (冻结契约 #7)
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

from app.indicators import pipeline
from app.enriched_generation import EnrichedGenerationSnapshot
from app.tickflow.repository import DataStore, KlineRepository

_LATEST = "2026-01-15"


def _instruments(symbols: list[str], names: list[str],
                 total: float | None = None, float_: float | None = None) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "name": names,
        "total_shares": [total] * n,
        "float_shares": [float_] * n,
    }, schema_overrides={"total_shares": pl.Float64, "float_shares": pl.Float64})


def _enriched_frame(symbols: list[str]) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols,
        "date": [date(2026, 1, 15)] * n,
        "open": [10.0] * n, "high": [10.5] * n, "low": [9.5] * n,
        "close": [10.0] * n, "volume": [1000.0] * n, "amount": [10000.0] * n,
    })


def _write(path: Path, df: pl.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(path)


def _build_repo(
    tmp_path: Path,
    enriched_symbols: list[str],
    stock_instruments: pl.DataFrame,
    etf_instruments: pl.DataFrame | None,
    monkeypatch,
) -> KlineRepository:
    """造好磁盘数据 + repo, 并把重活 (compute/最新日/live_agg/generation) 隔离。"""
    _write(tmp_path / "instruments" / "instruments.parquet", stock_instruments)
    if etf_instruments is not None:
        _write(tmp_path / "instruments_etf" / "instruments_etf.parquet", etf_instruments)
    _write(
        tmp_path / "kline_daily_enriched" / f"date={_LATEST}" / "part.parquet",
        _enriched_frame(enriched_symbols),
    )

    repo = KlineRepository(DataStore(tmp_path))
    repo._instruments_cache = None

    monkeypatch.setattr(repo, "_latest_enriched_date_duckdb", lambda: date(2026, 1, 15))
    monkeypatch.setattr(repo, "_build_live_agg", lambda latest: None)
    # v0.3.26 起读路径用区间版本快照 (get_enriched_generation_snapshot), 写路径
    # 仍以 get_matrix_data_generation 做换代比对。两者必须给同一个 token, 否则
    # _refresh_enriched_impl 会判「刷新期间数据换代」并丢弃缓存。
    monkeypatch.setattr(repo, "get_matrix_data_generation", lambda asset_type="stock": "gen")
    monkeypatch.setattr(
        repo, "get_enriched_generation_snapshot",
        lambda asset_type="stock": EnrichedGenerationSnapshot("gen", "gen"),
    )

    # compute 返回原始帧 (无 name/shares), 让 JOIN 成为唯一补全来源。
    def _fake_compute(df_hist, data_dir, instruments=None, historical_shares=None,
                      include_instrument_metadata=False):
        return df_hist

    monkeypatch.setattr(pipeline, "compute_enriched_history_window", _fake_compute)
    return repo


# ----------------------------------------------------------------------------
# 1) instruments 先加载, 且 name 非全 null
# ----------------------------------------------------------------------------


def test_refresh_enriched_loads_instruments_first(tmp_path: Path, monkeypatch) -> None:
    repo = _build_repo(
        tmp_path,
        ["600000.SH"],
        _instruments(["600000.SH"], ["浦发银行"], total=1.0, float_=2.0),
        etf_instruments=None,
        monkeypatch=monkeypatch,
    )

    calls: list[int] = []
    real_refresh = repo._refresh_instruments

    def spy():
        calls.append(1)
        real_refresh()

    monkeypatch.setattr(repo, "_refresh_instruments", spy)

    repo._refresh_enriched()

    assert calls == [1], "enriched 刷新前未先加载 instruments (冷启动顺序保险失效)"
    assert repo._instruments_cache is not None
    cached = repo._enriched_cache
    assert cached is not None and not cached.is_empty()
    assert "name" in cached.columns
    assert cached["name"].null_count() < cached.height, "name 列全 null (JOIN 被跳过)"


# ----------------------------------------------------------------------------
# 2) JOIN 补上 name / shares
# ----------------------------------------------------------------------------


def test_enriched_join_adds_name_and_shares(tmp_path: Path, monkeypatch) -> None:
    repo = _build_repo(
        tmp_path,
        ["600000.SH"],
        _instruments(["600000.SH"], ["浦发银行"], total=123.0, float_=456.0),
        etf_instruments=None,
        monkeypatch=monkeypatch,
    )

    repo._refresh_enriched()

    row = repo._enriched_cache.filter(pl.col("symbol") == "600000.SH").row(0, named=True)
    assert row["name"] == "浦发银行"
    assert row["total_shares"] == 123.0
    assert row["float_shares"] == 456.0


# ----------------------------------------------------------------------------
# 3) ETF name 回退 JOIN coalesce
# ----------------------------------------------------------------------------


def test_etf_name_backfill_coalesces(tmp_path: Path, monkeypatch) -> None:
    """ETF name 回退 JOIN 用 coalesce 补齐 (enriched 的 ETF symbol 在股票维表无 name)。

    回归守卫: 曾因 ``self._etf_instruments_cache or pl.DataFrame()`` 对 DataFrame
    求布尔真值 (ambiguous) 被 except 吞掉, 导致 ETF name 恒 null。
    """
    repo = _build_repo(
        tmp_path,
        ["600000.SH", "510300.SH"],
        _instruments(["600000.SH"], ["浦发银行"]),
        etf_instruments=_instruments(["510300.SH"], ["沪深300ETF"]),
        monkeypatch=monkeypatch,
    )

    repo._refresh_enriched()

    cached = repo._enriched_cache
    names = dict(zip(cached["symbol"].to_list(), cached["name"].to_list(), strict=True))
    assert names["600000.SH"] == "浦发银行"
    assert names["510300.SH"] == "沪深300ETF", "ETF name 未被回退 JOIN coalesce 补齐"


# ----------------------------------------------------------------------------
# 4) ETF name 回退 JOIN 异常被吞 + warning (冻结契约 #7)
# ----------------------------------------------------------------------------


def test_etf_name_backfill_swallows_exception(tmp_path: Path, monkeypatch, caplog) -> None:
    repo = _build_repo(
        tmp_path,
        ["600000.SH", "510300.SH"],
        _instruments(["600000.SH"], ["浦发银行"]),
        etf_instruments=_instruments(["510300.SH"], ["沪深300ETF"]),
        monkeypatch=monkeypatch,
    )

    def _boom():
        raise RuntimeError("etf instruments boom")

    monkeypatch.setattr(repo, "_refresh_etf_instruments", _boom)

    caplog.set_level(logging.WARNING, logger="app.tickflow.repository")
    repo._refresh_enriched()  # 不得抛出

    messages = [r.getMessage() for r in caplog.records]
    assert any("ETF name 回退 JOIN 失败" in m for m in messages), (
        f"ETF 回退 JOIN 异常未被记录 warning: {messages}"
    )
