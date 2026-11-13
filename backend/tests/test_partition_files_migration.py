"""迁移到 `partition_files` 的三处读点：分区只有 `part-stream-0.parquet` 时也必须可见。

这是整次迁移的**唯一**理由：上游首次写分区落 `part-stream-{i}.parquet`，第二次
追加才合并成 `part.parquet`。老写法 `glob("date=*/part.parquet")` 会把「刚写第一天」
静默当成无数据（2026-11-09 事故）。下面每个用例都同时断言「老写法确实漏」与
「新写法能看见」，否则测试无法证明迁移有意义。
"""

from __future__ import annotations

import os
import time
from datetime import date

import polars as pl

from app.services import mining_schedule, regime_builder, schema_audit


def _daily() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": ["600000.SH"],
            "date": [date(2026, 11, 9)],
            "open": [9.9],
            "high": [10.2],
            "low": [9.8],
            "close": [10.0],
            "volume": [100.0],
            "amount": [1000.0],
            "quote_ts": [1],
        }
    )


class _FakeRepo:
    """`enriched_date_set` / `detect_stale_dates` 只用到 `store.data_dir`。"""

    class store:
        pass

    def __init__(self, data_dir):
        self.store = type("_Store", (), {"data_dir": data_dir})()


# ───────────────────────── regime_builder ─────────────────────────


def test_enriched_date_set_sees_stream_only_partition(tmp_path):
    enriched = tmp_path / "kline_daily_enriched"
    for ds in ("2026-11-06", "2026-11-09"):
        d = enriched / f"date={ds}"
        d.mkdir(parents=True)
        # 11-09 只有流式首写文件：老 glob 看不到它
        (d / "part-stream-0.parquet").write_bytes(b"x")

    assert sorted(p.parent.name for p in enriched.glob("date=*/part.parquet")) == []

    dates = regime_builder.enriched_date_set(_FakeRepo(tmp_path))

    assert dates == {date(2026, 11, 6), date(2026, 11, 9)}


def test_enriched_date_set_skips_empty_shell_partition(tmp_path):
    enriched = tmp_path / "kline_daily_enriched"
    (enriched / "date=2026-11-06").mkdir(parents=True)
    (enriched / "date=2026-11-09").mkdir(parents=True)
    (enriched / "date=2026-11-09" / "part-stream-0.parquet").write_bytes(b"x")

    assert regime_builder.enriched_date_set(_FakeRepo(tmp_path)) == {date(2026, 11, 9)}


def test_detect_stale_dates_uses_newest_file_in_partition(tmp_path):
    """多文件分区取最新 mtime：stream 分片比 part.parquet 新时也要判为 stale。"""
    regime_builder.upsert_regime_history(
        tmp_path,
        pl.DataFrame({"date": [date(2026, 11, 6)], "state": ["range"], "score": [50]}),
    )
    regime_mtime = (tmp_path / "regime_history" / "part.parquet").stat().st_mtime

    enriched = tmp_path / "kline_daily_enriched"
    day = enriched / "date=2026-11-06"
    day.mkdir(parents=True)
    merged = day / "part.parquet"
    merged.write_bytes(b"old")
    old = regime_mtime - 100
    os.utime(merged, (old, old))
    # 之后追加的 stream 分片比 regime 新 —— 只看 part.parquet 会漏掉这次覆写
    stream = day / "part-stream-1.parquet"
    stream.write_bytes(b"new")
    future = time.time() + 10
    os.utime(stream, (future, future))

    stale = regime_builder.detect_stale_dates(tmp_path, _FakeRepo(tmp_path))

    assert date(2026, 11, 6) in stale


def test_detect_stale_dates_sees_stream_only_partition(tmp_path):
    regime_builder.upsert_regime_history(
        tmp_path,
        pl.DataFrame({"date": [date(2026, 11, 9)], "state": ["range"], "score": [50]}),
    )
    day = tmp_path / "kline_daily_enriched" / "date=2026-11-09"
    day.mkdir(parents=True)
    stream = day / "part-stream-0.parquet"
    stream.write_bytes(b"x")
    future = time.time() + 10
    os.utime(stream, (future, future))

    assert regime_builder.detect_stale_dates(tmp_path, _FakeRepo(tmp_path)) == [
        date(2026, 11, 9)
    ]


# ───────────────────────── schema_audit ─────────────────────────


def test_schema_audit_scans_stream_only_partition(tmp_path):
    day = tmp_path / "kline_daily" / "date=2026-11-09"
    day.mkdir(parents=True)
    _daily().write_parquet(day / "part-stream-0.parquet")

    assert list((tmp_path / "kline_daily").glob("date=*/part.parquet")) == []

    audit = schema_audit.audit_table(tmp_path, "kline_daily", last=1)

    assert audit.files == 1
    assert audit.recent_files == 1
    assert audit.recent_drift == []


def test_schema_audit_scans_every_file_in_multi_file_partition(tmp_path):
    """同一分区里 stream 分片与合并文件都要审计 —— 只取第一个会漏掉 schema 漂移。"""
    base = tmp_path / "kline_daily" / "date=2026-11-09"
    base.mkdir(parents=True)
    legacy = _daily().select("symbol", "close", "open", "high", "low", "volume", "amount", "date")
    legacy.write_parquet(base / "part.parquet")
    _daily().write_parquet(base / "part-stream-0.parquet")

    files = schema_audit._table_files(tmp_path, "kline_daily")

    # 路径按字符序排：`-` < `.`，故 stream 分片排在合并文件之前；两者都必须被扫到。
    assert [p.name for p in files] == ["part-stream-0.parquet", "part.parquet"]
    assert schema_audit.audit_table(tmp_path, "kline_daily").files == 2


def test_schema_audit_single_file_table_still_falls_back(tmp_path):
    base = tmp_path / "instruments"
    base.mkdir(parents=True)
    _daily().select("symbol", "close").write_parquet(base / "part.parquet")

    assert [p.name for p in schema_audit._table_files(tmp_path, "instruments")] == [
        "part.parquet"
    ]


# ───────────────────────── mining_schedule ─────────────────────────


def test_enriched_metadata_covers_stream_only_partition(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    for ds in ("2026-11-06", "2026-11-09"):
        d = root / f"date={ds}"
        d.mkdir(parents=True)
        (d / "part-stream-0.parquet").write_bytes(b"x")

    meta = mining_schedule._enriched_metadata(root)

    assert meta["partition_count"] == 2
    assert meta["first_partition"] == "date=2026-11-06"
    assert meta["last_partition"] == "date=2026-11-09"


def test_enriched_metadata_anchors_merged_file_first(tmp_path):
    """多文件分区只锚定第一个（part.parquet），digest 不随分片数/写入顺序抖动。"""
    root = tmp_path / "kline_daily_enriched"
    day = root / "date=2026-11-09"
    day.mkdir(parents=True)
    (day / "part.parquet").write_bytes(b"merged")
    before = mining_schedule._enriched_metadata(root)["metadata_digest"]

    (day / "part-stream-1.parquet").write_bytes(b"late-shard")

    assert mining_schedule._enriched_metadata(root)["metadata_digest"] == before


def test_enriched_metadata_skips_empty_shell_partition(tmp_path):
    root = tmp_path / "kline_daily_enriched"
    (root / "date=2026-11-06").mkdir(parents=True)
    day = root / "date=2026-11-09"
    day.mkdir(parents=True)
    (day / "part-stream-0.parquet").write_bytes(b"x")

    meta = mining_schedule._enriched_metadata(root)

    assert meta["partition_count"] == 1
    assert meta["first_partition"] == "date=2026-11-09"
