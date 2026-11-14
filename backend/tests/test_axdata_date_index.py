"""AxData 日期索引 (`app.services.axdata_date_index`) 的语义回归。

旧实现（已随 LGDB 工具一起删除）读的是 `data/.cache/lgdb_daily_index.json`
快照，用 mtime 判过期 —— 因为 LGDB 只能拉全表 keys（1998 万条 / 14~36s）。
AxData 的 `daily` 是按年分区的 parquet，直接聚合两列就是索引本身，所以
**刻意不写任何缓存文件**。本测试钉住替代实现必须保持的四条语义：

  1. 值带交易所后缀（`000001.SZ`），与旧实现的裸码不同；
  2. 日期键是 `YYYYMMDD` 字符串，且能接受 `YYYY-MM-DD` 入参；
  3. 只读指定分区 —— `year` / `trade_date` 给了就不碰其它年份；
  4. 失败一律降级为 `{}` + WARNING，绝不抛异常（ext 回补不允许阻断管道）。

全部走 tmp_path 造分区，不触网、不碰真实 `~/projects/axdata`。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl
import pytest

from app.services.axdata_date_index import load_date_index, partition_path

LOGGER_NAME = "app.services.axdata_date_index"


def _write_year(root: Path, year: int, rows: list[tuple[str, str]]) -> Path:
    """在 `{root}/core/table=daily/parquet/{year}/part.parquet` 写两列索引数据。"""
    path = partition_path(root, year)
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"ts_code": [c for c, _ in rows], "trade_date": [d for _, d in rows]}
    ).write_parquet(path)
    return path


def test_index_groups_by_date_with_exchange_suffix(tmp_path):
    _write_year(
        tmp_path,
        2026,
        [
            ("000001.SZ", "20261112"),
            ("600519.SH", "20261112"),
            ("000001.SZ", "20261113"),
        ],
    )

    idx = load_date_index(tmp_path, year=2026)

    assert idx == {
        "20261112": ["000001.SZ", "600519.SH"],
        "20261113": ["000001.SZ"],
    }, "值必须是带后缀的 ts_code（与旧实现的裸码不同），日期升序、代码升序"


def test_trade_date_accepts_dash_and_picks_year(tmp_path):
    """`trade_date` 支持 `YYYY-MM-DD`；不给 year 时按日期自动推年份只读一个分区。"""
    _write_year(tmp_path, 2026, [("600519.SH", "20261113")])
    _write_year(tmp_path, 2025, [("600519.SH", "20250102")])

    idx = load_date_index(tmp_path, trade_date="2026-11-13")

    assert idx == {"20261113": ["600519.SH"]}, "不得把 2025 分区的数据混进来"


def test_trade_date_without_rows_returns_empty(tmp_path):
    _write_year(tmp_path, 2026, [("600519.SH", "20261113")])

    assert load_date_index(tmp_path, trade_date="20261114") == {}


def test_only_requested_year_is_read(tmp_path):
    """`year` 给了就只读该年分区 —— 这是最快路径，也是不缓存的前提。"""
    _write_year(tmp_path, 2025, [("600519.SH", "20250102")])
    _write_year(tmp_path, 2026, [("000001.SZ", "20261113")])

    assert load_date_index(tmp_path, year=2025) == {"20250102": ["600519.SH"]}


def test_all_years_are_merged_without_year(tmp_path):
    _write_year(tmp_path, 2025, [("600519.SH", "20250102")])
    _write_year(tmp_path, 2026, [("000001.SZ", "20261113")])

    idx = load_date_index(tmp_path)

    assert sorted(idx) == ["20250102", "20261113"]


def test_missing_partition_degrades_to_empty_with_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        idx = load_date_index(tmp_path, year=2026)

    assert idx == {}, "分区缺失必须返回空 dict, 由调用方判「本日无标的可补」"
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def test_missing_root_degrades_to_empty(tmp_path, caplog):
    """连 `core/table=daily/parquet` 都没有时同样降级，不抛 OSError。"""
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        idx = load_date_index(tmp_path / "nowhere")

    assert idx == {}
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("bad", ["2026-1-2", "2026113", "20261113x", ""])
def test_unparsable_trade_date_returns_empty(tmp_path, bad):
    """无法判定日期时不猜 —— 直接空索引并告警。"""
    assert load_date_index(tmp_path, trade_date=bad) == {}


def test_dash_dates_in_partition_are_normalized(tmp_path):
    """分区里若存的是 `YYYY-MM-DD`，键仍归一成 `YYYYMMDD`。"""
    path = partition_path(tmp_path, 2026)
    path.parent.mkdir(parents=True)
    pl.DataFrame({"ts_code": ["600519.SH"], "trade_date": ["2026-11-13"]}).write_parquet(path)

    assert load_date_index(tmp_path, year=2026) == {"20261113": ["600519.SH"]}
