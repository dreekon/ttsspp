"""`sector_rotation._prev_daily_close` 迁移对拍（阶段 2 的第一张表：kline_daily）。

迁移前它自己拼 `kline_daily/date=*/part.parquet` 并自己枚举日期；迁移后走
`services.table_reader.read_table`。本文件钉住三件事：

1. **迁移前后结果逐值相等**（同一份 tmp_path 数据，两套实现都跑一遍）；
2. **流式落盘命名可读**（迁移的主要动机：`part-stream-*.parquet` 以前读不到）；
3. **没有 date 列的精简分区不会退化成空**（迁移时踩到的真实约束）。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services.sector_rotation import _prev_daily_close

DAY = "2026-09-11"
PREV = "2026-09-10"
BEFORE = "2026-09-09"


def _bare_expr():
    return pl.col("symbol").str.replace(r"\.(SH|SZ|BJ)$", "")


def _legacy_prev_daily_close(data_dir: Path, target_date: str) -> pl.DataFrame | None:
    """迁移前的实现，原样保留作对拍基准。"""
    daily = data_dir / "kline_daily"
    if not daily.exists():
        return None
    dates = sorted(
        d.name[5:]
        for d in daily.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").is_file()
    )
    prevs = [d for d in dates if d < target_date]
    if not prevs:
        return None
    try:
        df = pl.read_parquet(
            daily / f"date={prevs[-1]}" / "part.parquet", columns=["symbol", "close"]
        )
    except Exception:  # noqa: BLE001
        return None
    return (
        df.with_columns(_bare_expr().alias("_bare"))
        .select([pl.col("_bare"), pl.col("close").cast(pl.Float64).alias("prev_close")])
        .filter(pl.col("prev_close").is_finite() & (pl.col("prev_close") > 0))
        .unique(subset=["_bare"], keep="last")
    )


def _write_daily(data_dir: Path, day: str, rows: list[dict], name: str = "part.parquet") -> None:
    d = data_dir / "kline_daily" / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(d / name)


def _rows(closes: dict[str, float], with_date: bool = True) -> list[dict]:
    out = []
    for sym, close in closes.items():
        row = {"symbol": sym, "close": close}
        if with_date:
            row["date"] = date.fromisoformat(PREV)
        out.append(row)
    return out


def _as_map(df: pl.DataFrame | None) -> dict[str, float] | None:
    if df is None:
        return None
    return dict(zip(df["_bare"].to_list(), df["prev_close"].to_list()))


def test_matches_legacy_implementation_value_for_value(tmp_path):
    """迁移前后必须逐值相等 —— 这是「读侧等价替换」的最低要求。"""
    _write_daily(tmp_path, BEFORE, _rows({"000001.SZ": 9.5, "000002.SZ": 8.0}))
    _write_daily(tmp_path, PREV, _rows({
        "000001.SZ": 10.0, "000002.SZ": 8.5,
        "600000.SH": 12.3, "830799.BJ": 5.1,
        "000003.SZ": 0.0,        # 前收 0 应被剔除
        "000004.SZ": -1.0,       # 负值应被剔除
    }))
    # 目标日之后还有一天：不能被读到
    _write_daily(tmp_path, DAY, _rows({"000001.SZ": 99.0}))

    legacy = _as_map(_legacy_prev_daily_close(tmp_path, DAY))
    current = _as_map(_prev_daily_close(tmp_path, DAY))

    assert current == legacy
    assert set(current) == {"000001", "000002", "600000", "830799"}


def test_reads_stream_named_partition(tmp_path):
    """迁移的主要动机：首写落 part-stream-0.parquet 的分区，旧实现完全读不到。"""
    _write_daily(tmp_path, PREV, _rows({"000001.SZ": 10.0}), name="part-stream-0.parquet")

    legacy = _legacy_prev_daily_close(tmp_path, DAY)
    current = _as_map(_prev_daily_close(tmp_path, DAY))

    assert legacy is None, "旧实现在流式命名下必然读不到（这正是要修的问题）"
    assert current == {"000001": 10.0}


def test_partition_without_date_column_does_not_degrade_to_empty(tmp_path):
    """精简分区（只有 symbol+close）没有 date 列，不能被 NULL 过滤成空。"""
    _write_daily(tmp_path, PREV, _rows({"000001.SZ": 10.0}, with_date=False))

    current = _as_map(_prev_daily_close(tmp_path, DAY))

    assert current == {"000001": 10.0}


def test_returns_none_when_no_earlier_partition(tmp_path):
    _write_daily(tmp_path, DAY, _rows({"000001.SZ": 10.0}))

    assert _prev_daily_close(tmp_path, DAY) is None


def test_returns_none_when_table_missing(tmp_path):
    assert _prev_daily_close(tmp_path, DAY) is None


def test_picks_the_most_recent_partition_before_target(tmp_path):
    """目标日之前有多个分区时取最近的一个，不是最早也不是全区间混读。"""
    _write_daily(tmp_path, "2026-08-20", _rows({"000001.SZ": 1.0}))
    _write_daily(tmp_path, BEFORE, _rows({"000001.SZ": 2.0}))
    _write_daily(tmp_path, PREV, _rows({"000001.SZ": 3.0}))

    assert _as_map(_prev_daily_close(tmp_path, DAY)) == {"000001": 3.0}


def test_ignores_partitions_after_target(tmp_path):
    _write_daily(tmp_path, PREV, _rows({"000001.SZ": 3.0}))
    _write_daily(tmp_path, DAY, _rows({"000001.SZ": 4.0}))

    assert _as_map(_prev_daily_close(tmp_path, DAY)) == {"000001": 3.0}
