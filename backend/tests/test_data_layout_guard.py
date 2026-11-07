"""L-01 数据布局守卫 — 仓库数据必须按 ``date=YYYY-MM-DD`` 日分区, 禁止 ``year=`` 分区。

背景 (A 档移植): 数据布局被锁死为日分区。一旦回归出 ``year=`` 分区,
``KlineRepository._daily_partition_files`` 会判定布局不可识别并回退到全量 glob,
日K热路径的"只读区间分区"优化静默失效 (冷页缓存下从 0.14s 劣化到 ~19s)。
本文件把该布局冻结成守卫。

覆盖:
  - 仓库真实 ``data/`` 无 ``year=`` 分区
  - ``app/`` 下无 ``partition_layout`` 模块被引用
  - 走仓库真实写入路径 (日线 + 分钟) 落盘后, 新目录全部是 ``date=`` 前缀
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

from app.services import kline_sync
from app.tickflow.repository import DataStore, KlineRepository

# backend/tests/test_data_layout_guard.py → parents[2] = 仓库根
REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_DATA_DIR = REPO_ROOT / "data"


def _year_dirs(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("year=*") if p.is_dir())


@pytest.mark.smoke
def test_no_year_partition_in_repo_data() -> None:
    """仓库真实 ``data/`` 树里不得存在任何 ``year=`` 分区目录。"""
    if not REPO_DATA_DIR.exists():
        pytest.skip(f"仓库无 data/ 目录, 跳过实时布局扫描: {REPO_DATA_DIR}")
    offenders = _year_dirs(REPO_DATA_DIR)
    assert offenders == [], f"仓库 data/ 出现 year= 分区 (布局回归): {offenders[:10]}"


def test_no_partition_layout_module() -> None:
    """不得存在 ``app/partition_layout.py``, 且全 ``app/**.py`` 无该模块引用。"""
    app_dir = REPO_ROOT / "backend" / "app"
    assert app_dir.is_dir(), f"未找到 app 目录: {app_dir}"
    assert not (app_dir / "partition_layout.py").exists(), (
        "app/partition_layout.py 复活 —— 与 date= 日分区契约冲突"
    )

    needles = ("import partition_layout", "from app.partition_layout")
    hits: list[tuple[str, str]] = []
    for py in app_dir.rglob("*.py"):
        text = py.read_text(encoding="utf-8", errors="ignore")
        for needle in needles:
            if needle in text:
                hits.append((str(py.relative_to(REPO_ROOT)), needle))
    assert hits == [], f"仍存在 partition_layout 引用: {hits}"


def test_repository_roundtrip_writes_only_date_dirs(tmp_path: Path) -> None:
    """最强守卫: 用仓库真实写入路径写日线 + 分钟数据, 断言新目录全是 ``date=``。"""
    repo = KlineRepository(DataStore(tmp_path))

    daily = pl.DataFrame({
        "symbol": ["600000.SH"],
        "date": [date(2026, 1, 5)],
        "open": [10.0], "high": [10.1], "low": [9.9], "close": [10.0],
        "volume": [100.0], "amount": [1000.0],
    })
    # 仓库真实日线分区写入路径 (merge-upsert, 按 date 分区)
    repo._write_daily_partition(daily, "kline_daily", writer="daily_pipeline")

    minute = pl.DataFrame({
        "symbol": ["600000.SH"],
        "datetime": [datetime(2026, 1, 5, 9, 31, 0)],
        "open": [10.0], "high": [10.1], "low": [9.9], "close": [10.0],
        "volume": [100.0], "amount": [1000.0],
    })
    # 仓库真实分钟分区写入路径
    kline_sync._write_minute_partition(
        minute, tmp_path / "kline_minute", writer="minute_pipeline"
    )

    partition_dirs = [
        p.name
        for p in tmp_path.rglob("*")
        if p.is_dir() and (p.name.startswith("date=") or p.name.startswith("year="))
    ]
    assert partition_dirs, "未产生任何分区目录 —— 写入路径未生效, 守卫无效"
    assert all(name.startswith("date=") for name in partition_dirs), (
        f"出现非 date= 分区目录: {sorted(partition_dirs)}"
    )
    assert _year_dirs(tmp_path) == [], f"写入路径产生了 year= 分区: {_year_dirs(tmp_path)}"

    # 具体落盘位置核对
    assert (tmp_path / "kline_daily" / "date=2026-01-05" / "part.parquet").is_file()
    assert (tmp_path / "kline_minute" / "date=2026-01-05" / "part.parquet").is_file()
