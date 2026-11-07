from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from app.services.live_retention import plan_retention, run_retention


def _partition(root, table: str, day: date) -> None:
    path = root / table / f"date={day.isoformat()}" / "part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600000.SH"], "date": [day]}).write_parquet(path)


def test_retention_keeps_hot_window_and_archives_older(tmp_path):
    today = date(2026, 11, 6)
    hot = today - timedelta(days=1)
    archive = today - timedelta(days=20)
    expired = today - timedelta(days=45)
    for day in (hot, archive, expired):
        _partition(tmp_path, "kline_daily_live", day)
    # live 归档/删除的前提是同日 canonical 已发布（否则 live 是唯一副本）。
    for day in (archive, expired):
        _partition(tmp_path, "kline_daily", day)

    actions = plan_retention(tmp_path, today=today, hot_days=5, archive_days=30)
    kinds = {(a.kind, a.day) for a in actions}

    assert ("archive", archive) in kinds
    assert ("delete", expired) in kinds
    assert not any(day == hot for _kind, day in kinds)


def test_retention_dry_run_does_not_move_or_delete(tmp_path):
    today = date(2026, 11, 6)
    archive = today - timedelta(days=20)
    _partition(tmp_path, "kline_minute_live", archive)
    _partition(tmp_path, "kline_minute", archive)

    result = run_retention(tmp_path, today=today, dry_run=True)

    assert result["dry_run"] is True
    assert result["archived"] == 0
    assert (tmp_path / "kline_minute_live" / f"date={archive}" / "part.parquet").exists()


def test_retention_skips_live_without_canonical_copy(tmp_path):
    today = date(2026, 11, 6)
    archive = today - timedelta(days=20)
    expired = today - timedelta(days=45)
    _partition(tmp_path, "kline_daily_live", archive)
    _partition(tmp_path, "kline_daily_live", expired)

    actions = plan_retention(tmp_path, today=today, hot_days=5, archive_days=30)

    assert actions == []
    result = run_retention(tmp_path, today=today, dry_run=False)
    assert result["archived"] == 0
    assert result["deleted"] == 0
    assert (tmp_path / "kline_daily_live" / f"date={archive}" / "part.parquet").exists()
    assert (tmp_path / "kline_daily_live" / f"date={expired}" / "part.parquet").exists()


def test_retention_apply_moves_partition_and_never_touches_canonical(tmp_path):
    today = date(2026, 11, 6)
    archive = today - timedelta(days=20)
    _partition(tmp_path, "kline_daily_live", archive)
    _partition(tmp_path, "kline_daily", archive)

    result = run_retention(tmp_path, today=today, dry_run=False)

    assert result["archived"] == 1
    assert (tmp_path / "archive" / "live" / "kline_daily_live" / f"date={archive}" / "part.parquet").exists()
    assert not (tmp_path / "kline_daily_live" / f"date={archive}").exists()
    assert (tmp_path / "kline_daily" / f"date={archive}" / "part.parquet").exists()
