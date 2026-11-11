from __future__ import annotations

from datetime import date, datetime

import polars as pl
import pytest

from app.tickflow.repository import CanonicalWriteDeniedError, DataStore, KlineRepository


def _daily(day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [day],
        "open": [close],
        "high": [close],
        "low": [close],
        "close": [close],
        "volume": [1000.0],
        "amount": [close * 1000],
    })


def _minute(day: date, close: float) -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH"],
        "datetime": [datetime.combine(day, datetime.min.time()).replace(hour=9, minute=30)],
        "open": [close],
        "high": [close],
        "low": [close],
        "close": [close],
        "volume": [100.0],
        "amount": [close * 100],
        "source": ["gtimg"],
    })


def test_canonical_writer_guard_rejects_non_owner(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    frame = _daily(date(2026, 11, 6), 10.0)

    with pytest.raises(CanonicalWriteDeniedError):
        repo._write_daily_partition(frame, "kline_daily", writer="realtime_quote")

    repo._write_daily_partition(frame, "kline_daily", writer="daily_pipeline")
    assert (tmp_path / "kline_daily" / "date=2026-11-06" / "part.parquet").exists()


def test_intraday_writes_only_touch_live_tables(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    repo.flush_live_daily(_daily(day, 10.0))
    repo.flush_live_enriched_asset("stock", _daily(day, 10.0))

    assert (tmp_path / "kline_daily_live" / f"date={day}" / "part.parquet").exists()
    assert (tmp_path / "kline_daily_enriched_live" / f"date={day}" / "part.parquet").exists()
    assert not (tmp_path / "kline_daily" / f"date={day}").exists()
    assert not (tmp_path / "kline_daily_enriched" / f"date={day}").exists()


def test_auto_read_uses_live_until_canonical_publishes(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    yesterday = date(2026, 11, 5)
    today = date(2026, 11, 6)

    repo.append_enriched(_daily(yesterday, 10.0), writer="daily_pipeline")
    repo.flush_live_enriched_asset("stock", _daily(today, 11.0))

    auto = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="auto",
    )
    canonical = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="canonical",
    )
    live = repo.get_daily_asset(
        "stock", "600000.SH", yesterday, today,
        columns=["date", "close"], phase="live",
    )

    assert auto.sort("date")["date"].to_list() == [yesterday, today]
    assert auto["close"].to_list() == [10.0, 11.0]
    assert canonical["date"].to_list() == [yesterday]
    assert live["date"].to_list() == [today]


def test_canonical_publish_supersedes_live_for_same_day(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    repo.flush_live_enriched_asset("stock", _daily(day, 11.0))
    repo.append_enriched(_daily(day, 10.5), writer="daily_pipeline")

    auto = repo.get_daily_asset(
        "stock", "600000.SH", day, day, columns=["date", "close"], phase="auto",
    )
    assert auto["close"].to_list() == [10.5]


def test_minute_read_falls_back_to_live_and_prefers_canonical(tmp_path):
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    live_dir = tmp_path / "kline_minute_live" / f"date={day}"
    live_dir.mkdir(parents=True)
    _minute(day, 11.0).write_parquet(live_dir / "part.parquet")

    assert repo.get_minute("600000.SH", day)["close"].to_list() == [11.0]
    assert repo.get_minute("600000.SH", day, include_live=False).is_empty()

    canonical_dir = tmp_path / "kline_minute" / f"date={day}"
    canonical_dir.mkdir(parents=True)
    _minute(day, 10.5).write_parquet(canonical_dir / "part.parquet")

    assert repo.get_minute("600000.SH", day)["close"].to_list() == [10.5]


def test_minute_by_dates_include_live_is_opt_in(tmp_path):
    """按日期批量读: 默认只读 canonical (回测/回放), 显式 include_live 才补缺。

    回归: 盘中分钟策略走 get_minute_by_dates, 曾因只读 canonical 而在当日
    恒返回 0 行 (选股结果为空)。
    """
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)

    live_dir = tmp_path / "kline_minute_live" / f"date={day}"
    live_dir.mkdir(parents=True)
    _minute(day, 11.0).write_parquet(live_dir / "part.parquet")

    assert repo.get_minute_by_dates(["600000.SH"], [day]).is_empty()
    live = repo.get_minute_by_dates(["600000.SH"], [day], include_live=True)
    assert live["close"].to_list() == [11.0]

    canonical_dir = tmp_path / "kline_minute" / f"date={day}"
    canonical_dir.mkdir(parents=True)
    _minute(day, 10.5).write_parquet(canonical_dir / "part.parquet")

    published = repo.get_minute_by_dates(["600000.SH"], [day], include_live=True)
    assert published["close"].to_list() == [10.5]


def test_canonical_writer_guard_rejects_anonymous_writer(tmp_path):
    """匿名写入不能被当成 owner，否则新增写入口忘传 writer 就绕过守卫。"""
    repo = KlineRepository(DataStore(tmp_path))
    frame = _daily(date(2026, 11, 6), 10.0)

    with pytest.raises(CanonicalWriteDeniedError):
        repo._write_daily_partition(frame, "kline_daily")


def test_canonical_latest_ignores_empty_publish_directory(tmp_path):
    """只有 date= 目录、没有 part.parquet 时不算已发布。"""
    repo = KlineRepository(DataStore(tmp_path))
    day = date(2026, 11, 6)
    (tmp_path / "kline_daily_enriched" / f"date={day}").mkdir(parents=True)

    assert repo.canonical_enriched_latest_date("stock") is None


def test_latest_partition_date_skips_empty_newer_directory(tmp_path):
    """最新日期目录为空 (发布中) 时, 回退到上一个有数据的分区。"""
    from app.tickflow.repository import _latest_partition_date, _partition_dates

    base = tmp_path / "kline_daily_enriched"
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_enriched(_daily(date(2026, 11, 5), 10.0), writer="daily_pipeline")
    (base / "date=2026-11-06").mkdir(parents=True)  # 空目录: 尚未落数据

    assert _partition_dates(base) == ["2026-11-05"]
    assert _latest_partition_date(base) == "2026-11-05"
    assert repo.canonical_enriched_latest_date("stock") == date(2026, 11, 5)


def test_canonical_refresh_never_merges_live_rows(tmp_path):
    """canonical 已发布日期不得混入 live 行（按日期整体排除）。"""
    repo = KlineRepository(DataStore(tmp_path))
    published = date(2026, 11, 6)

    repo.append_enriched(_daily(published, 10.0), writer="daily_pipeline")
    live_extra = _daily(published, 20.0).with_columns(pl.lit("600001.SH").alias("symbol"))
    repo.flush_live_enriched_asset(
        "stock", pl.concat([_daily(published, 99.0), live_extra]),
    )

    repo._refresh_enriched(include_live=True)
    cache = repo._enriched_cache
    assert cache is not None
    assert cache.filter(pl.col("symbol") == "600000.SH")["close"].to_list() == [10.0]
    assert cache.filter(pl.col("symbol") == "600001.SH").is_empty()


def test_canonical_read_does_not_rebuild_live_cache(tmp_path, monkeypatch):
    """canonical 读与 auto/live 读共用缓存槽位会互相踢掉对方。

    回归: 盘中每 1s 的实时轮询 (auto, 含 live) 与研究路径 (canonical) 交替
    重建, 2026-11-10 实测 204 次/日、109 次 latest-date 翻转。canonical 读
    必须从已发布历史缓存切片, 不得改写 auto 的 live 缓存。
    """
    repo = KlineRepository(DataStore(tmp_path))
    published = date(2026, 11, 6)
    live_day = date(2026, 11, 9)
    repo.append_enriched(_daily(published, 10.0), writer="daily_pipeline")
    repo.flush_live_enriched_asset("stock", _daily(live_day, 11.0))
    # 生产里历史缓存由启动预热建好; 先建一次, 再观察稳定状态下的读行为。
    repo._refresh_enriched()

    rebuilds: list[bool] = []
    real_impl = repo._refresh_enriched_impl

    def spy_impl(*, include_live: bool = True):
        rebuilds.append(include_live)
        return real_impl(include_live=include_live)

    monkeypatch.setattr(repo, "_refresh_enriched_impl", spy_impl)

    for _ in range(3):
        auto, auto_day = repo.get_enriched_latest()
        assert auto_day == live_day
        assert auto["close"].to_list() == [11.0]

        canonical, canonical_day = repo.get_enriched_latest(phase="canonical")
        assert canonical_day == published
        assert canonical["close"].to_list() == [10.0]

        # canonical 读不得改写 auto 持有的 live 缓存。
        assert repo._enriched_cache_date == live_day
        assert repo._enriched_cache_from_live is True

    assert rebuilds == [], "canonical 与 auto 交替读不得触发任何重建"


def test_canonical_read_fails_closed_without_published_history(tmp_path):
    """无 canonical 数据时 canonical 读返回空, 不得回退到 live 行。"""
    repo = KlineRepository(DataStore(tmp_path))
    repo.flush_live_enriched_asset("stock", _daily(date(2026, 11, 9), 11.0))

    canonical, day = repo.get_enriched_latest(phase="canonical")
    assert canonical.is_empty()
    assert day is None
