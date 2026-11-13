"""depth5 读路径必须认 `part-stream-{i}.parquet`。

上游首次写一个分区落的是 `part-stream-{i}.parquet`, 第二次追加才合并成
`part.parquet`。depth_service 原来自己拼 `date=.../part.parquet`, 于是
「刚定版第一天」的 sealed 在重启恢复 / 历史查询 / 就绪判定里都不可见
(2026-11-09 事故同型)。本文件用 `tmp_path` 造假 data_dir 钉住这个语义,
并且显式断言老写法确实会失败 —— 否则测不出迁移的理由。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.services.depth_service import DepthService

DAY = date(2026, 11, 9)

ROWS = [
    {
        "symbol": "600000",
        "sealed_up": True,
        "sealed_down": None,
        "ask1_vol": 0,
        "bid1_vol": 12300,
        "status": "limit_up",
        "fetched_at": 1762700000.0,
    },
    {
        "symbol": "000001",
        "sealed_up": None,
        "sealed_down": False,
        "ask1_vol": 5600,
        "bid1_vol": 0,
        "status": "limit_down",
        "fetched_at": 1762700000.0,
    },
]


def _write_stream_partition(root: Path, day: date = DAY) -> Path:
    """只写 `part-stream-0.parquet` —— 模拟分区首次落盘、尚未合并的形态。"""
    part = root / "depth5" / f"date={day.isoformat()}" / "part-stream-0.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(ROWS, schema={
        "symbol": pl.Utf8,
        "sealed_up": pl.Boolean,
        "sealed_down": pl.Boolean,
        "ask1_vol": pl.Int64,
        "bid1_vol": pl.Int64,
        "status": pl.Utf8,
        "fetched_at": pl.Float64,
    }).write_parquet(part)
    return part


def _service(root: Path) -> DepthService:
    service = DepthService()
    service._repo = SimpleNamespace(store=SimpleNamespace(data_dir=root))
    return service


def test_old_part_parquet_splice_would_miss_stream_partition(tmp_path):
    """迁移理由本身: 老写法拼出的路径在 stream 分区里根本不存在。"""
    _write_stream_partition(tmp_path)
    old_path = tmp_path / "depth5" / f"date={DAY.isoformat()}" / "part.parquet"

    # 老写法先 out.exists() 早退, 即使强读也会直接炸 —— 两种表现都读不到数据
    assert not old_path.exists()
    with pytest.raises(FileNotFoundError):
        pl.read_parquet(old_path)


def test_read_from_parquet_sees_stream_partition(tmp_path):
    _write_stream_partition(tmp_path)

    result = _service(tmp_path)._read_from_parquet(DAY, is_down=False)

    assert set(result) == {"600000", "000001"}
    assert result["600000"] == {"sealed": True, "vol": 12300, "ready": True, "age": None}
    assert result["000001"]["sealed"] is None


def test_read_from_parquet_is_down_switches_columns(tmp_path):
    _write_stream_partition(tmp_path)

    result = _service(tmp_path)._read_from_parquet(DAY, is_down=True)

    assert result["000001"] == {"sealed": False, "vol": 5600, "ready": True, "age": None}


def test_restore_from_parquet_sees_stream_partition(tmp_path):
    _write_stream_partition(tmp_path)
    service = _service(tmp_path)

    service._restore_from_parquet(DAY)

    assert service._sealed_ready is True
    assert service._sealed_date == DAY
    assert service._persisted_date == DAY
    assert set(service._sealed_cache) == {"600000", "000001"}
    assert service._sealed_cache["600000"]["fetched_ts"] == pytest.approx(1762700000.0)


def test_restore_from_parquet_returns_quietly_when_partition_absent(tmp_path):
    """原 `out.exists()` 早退语义: 没分区就什么都不做, 不抛错、不置 ready。"""
    service = _service(tmp_path)

    service._restore_from_parquet(DAY)

    assert service._sealed_ready is False
    assert service._sealed_cache == {}


def test_persisted_for_date_sees_stream_partition(tmp_path):
    _write_stream_partition(tmp_path)
    service = _service(tmp_path)

    assert service._persisted_for_date(DAY) is True
    assert service._persisted_for_date(date(2026, 11, 8)) is False


def test_read_from_parquet_degrades_on_broken_partition(tmp_path):
    """坏分区: read_table 抛错不能把查询路径打崩, 只降级为空 map。"""
    part = tmp_path / "depth5" / f"date={DAY.isoformat()}" / "part-stream-0.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"not a parquet file")

    assert _service(tmp_path)._read_from_parquet(DAY, is_down=False) == {}


def test_write_path_still_writes_part_parquet(tmp_path):
    """落盘契约不变: _persist 仍然写 part.parquet(读侧兼容 stream 命名, 写侧不改)。"""
    service = _service(tmp_path)
    service._sealed_cache = {
        "600000": {
            "sealed_up": True,
            "sealed_down": None,
            "ask1_vol": 0,
            "bid1_vol": 12300,
            "status": "limit_up",
            "fetched_ts": 1762700000.0,
        }
    }

    service._persist(DAY)

    out = tmp_path / "depth5" / f"date={DAY.isoformat()}" / "part.parquet"
    assert out.is_file()
    assert pl.read_parquet(out).height == 1
    # 写出来的文件读侧也能看见(走 read_table)
    assert set(service._read_from_parquet(DAY, is_down=False)) == {"600000"}
