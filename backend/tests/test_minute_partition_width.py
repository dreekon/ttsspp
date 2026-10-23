"""分钟K分区/批次列宽不一致 — `unable to append to a DataFrame of width 9 with a DataFrame of width 8`。

2026-10-22 盘后 sync_minute 作业 (295 批全部拉完后) 失败于该报错:
- 报错措辞与 pandas 同名, 但本项目无 pandas —— 实际由 polars 的 concat/vstack 抛出,
  且 polars concat 是**按位置**对齐 (diagonal 也只按列名、不按列序), 列宽/列序
  任一不一致直接抛。
- 触发面: 分钟K分区有三条写入链 (盘后同步 8 列 / 分时缓冲落盘 9 列含 source /
  单股补齐), 任一链留下的缺列分区都会让后续 `_write_minute_partition` 的
  「读旧→concat」整体抛错; custom provider 侧上游对部分标的返回 `{"data": []}`,
  空批次若返回零宽帧同样连坐整轮。

本测试锁住两处修复:
1) `_read_minute_partition_wide`: 缺列分区识别为残缺 → 重建, 而不是 concat 抛错;
2) `GenericHTTPProvider._normalize_minute`: 空批次返回带完整 schema 的空帧。

直接 `python backend/tests/test_minute_partition_width.py` 运行 (仓库无 pytest 依赖)。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import polars as pl  # noqa: E402

from app.data_providers.custom.provider import GenericHTTPProvider  # noqa: E402
from app.services import kline_sync  # noqa: E402


def _minute_rows(symbols: list[str], source: str = "lgdb") -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": symbols,
            "datetime": ["2026-10-22 09:30:00"] * len(symbols),
            "open": [1.0] * len(symbols),
            "close": [1.0] * len(symbols),
            "high": [1.0] * len(symbols),
            "low": [1.0] * len(symbols),
            "volume": [100.0] * len(symbols),
            "amount": [100.0] * len(symbols),
            "source": [source] * len(symbols),
        }
    ).with_columns(pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us"))


def test_legacy_width_error_is_reproducible() -> None:
    """旧写法 (位置 concat) 在列宽不一致时确实抛该报错 — 防止修复被误删。"""
    narrow = _minute_rows(["000001.SZ"]).drop("source")
    wide = _minute_rows(["000001.SZ"])
    try:
        pl.concat([narrow, wide])
    except pl.exceptions.ShapeError as e:
        assert "unable to append to a DataFrame of width" in str(e)
    else:  # pragma: no cover - polars 行为变化会走到这里
        raise AssertionError("polars 位置 concat 未抛列宽错误, 请复核本测试前提")


def test_write_fills_missing_columns_without_dropping_history() -> None:
    """缺 source/amount 的残缺分区: 补齐列并保留历史行 (2026-10-23 语义变更)。

    旧行为是"读取返回 None → 整体重建", 会把历史行全部丢弃。实测本机曾有 26 个
    分区 (含 12 个百万行级, 合计约 1200 万行) 缺 source 列, 一旦被写入触及即整体丢失,
    故改为补齐列 (缺失值 null), 只有连 symbol/datetime 都缺时才放弃重建。
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        part_dir = root / "date=2026-10-22"
        part_dir.mkdir()
        legacy = _minute_rows(["000001.SZ"]).drop(["source", "amount"])
        legacy.write_parquet(part_dir / "part.parquet")

        got = kline_sync._read_minute_partition_wide(part_dir / "part.parquet")
        assert got is not None, "缺 source/amount 不应判为不可用"
        assert list(got.columns) == list(kline_sync._MINUTE_CANONICAL_COLUMNS)
        assert got.height == 1  # 历史行保留
        assert got["source"].to_list() == [None]  # 补列值为 null

        written = kline_sync._write_minute_partition(_minute_rows(["000002.SZ"]), root)
        out = pl.read_parquet(part_dir / "part.parquet")
        assert written == 2
        assert sorted(out["symbol"].to_list()) == ["000001.SZ", "000002.SZ"]  # 历史未被丢

        # 再写一轮: 三行并存
        kline_sync._write_minute_partition(_minute_rows(["000003.SZ"]), root)
        out2 = pl.read_parquet(part_dir / "part.parquet")
        assert sorted(out2["symbol"].to_list()) == ["000001.SZ", "000002.SZ", "000003.SZ"]


def test_write_aligns_columns_by_name_not_position() -> None:
    """存量列序与新增不同 (含可选列缺失) 时, 按列名对齐, 不抛列宽/列名错误。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        part_dir = root / "date=2026-10-22"
        part_dir.mkdir()
        # 另一条写入链留下的分区: 列序不同、且缺 amount
        shifted = (
            _minute_rows(["000001.SZ"])
            .drop("amount")
            .select(["close", "symbol", "datetime", "open", "high", "low", "volume", "source"])
        )
        shifted.write_parquet(part_dir / "part.parquet")
        got = kline_sync._read_minute_partition_wide(part_dir / "part.parquet")
        assert got is not None
        assert list(got.columns) == list(kline_sync._MINUTE_CANONICAL_COLUMNS)  # 列序归一
        assert got.height == 1  # 历史行保留

        written = kline_sync._write_minute_partition(_minute_rows(["000009.SZ"]), root)
        assert written == 2  # 历史 1 行 + 新增 1 行
        out = pl.read_parquet(part_dir / "part.parquet")
        assert list(out.columns) == list(kline_sync._MINUTE_CANONICAL_COLUMNS)
        assert sorted(out["symbol"].to_list()) == ["000001.SZ", "000009.SZ"]


def test_normalize_minute_empty_batch_keeps_schema() -> None:
    """上游空批次返回带完整 schema 的空帧, 与正常批次 concat 安全。"""
    empty = GenericHTTPProvider._normalize_minute(pl.DataFrame())
    assert empty.height == 0
    assert set(GenericHTTPProvider._MINUTE_SCHEMA) <= set(empty.columns)

    full = GenericHTTPProvider._normalize_minute(
        pl.DataFrame(
            {
                "symbol": ["600519.SH"],
                "datetime": ["2026-10-21 09:30:00"],
                "open": [1.0],
                "high": [1.0],
                "low": [1.0],
                "close": [1.0],
                "volume": [1.0],
                "amount": [1.0],
            }
        )
    )
    schema = GenericHTTPProvider._MINUTE_SCHEMA
    aligned = [
        df.select([pl.col(c) if c in df.columns else pl.lit(None, dtype=t).alias(c)
                   for c, t in schema.items()])
        for df in (empty, full)
    ]
    out = pl.concat(aligned, how="diagonal_relaxed")
    assert out.height == 1
    assert out["symbol"].to_list() == ["600519.SH"]


if __name__ == "__main__":
    test_legacy_width_error_is_reproducible()
    test_write_rebuilds_partition_missing_columns()
    test_write_aligns_columns_by_name_not_position()
    test_normalize_minute_empty_batch_keeps_schema()
    print("ok: minute partition width tests passed")
