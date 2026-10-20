"""L-03 A4 日线分区枚举等价性。

``KlineRepository._daily_partition_files`` 用 ``os.scandir`` 只列出 [start, end]
区间内实际存在的 ``date=`` 分区文件, 交给 polars 精确读取 (替代全量 glob) 以
避免摊开 1000+ parquet footer。必须保证 **枚举路径与全量 glob 的结果集完全相等**
(missing 0 / extra 0), 否则会静默漏数据。

同时锁定: 布局无法识别 (出现 ``year=`` 非日期目录 / 区间无分区) 时返回 None
以触发回退; 且批量路径 ``_scan_daily_batch`` 与单标路径 ``_scan_daily_symbol``
对同一数据产出完全一致 (工程师 M-07 的等价性).

参考: ``app/tickflow/repository.py:1906`` (_daily_partition_files),
      ``:1939`` (_scan_daily_symbol), ``:1958`` (_scan_daily_batch)。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
from polars.testing import assert_frame_equal

from app.tickflow.repository import DataStore, KlineRepository


def _write_partition(base: Path, day: str, symbol: str = "600000.SH", close: float = 1.0) -> Path:
    d = base / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "part.parquet"
    pl.DataFrame({
        "symbol": [symbol],
        "date": [date.fromisoformat(day)],
        "open": [close], "high": [close], "low": [close], "close": [close],
        "volume": [100.0], "amount": [1000.0],
    }).write_parquet(f)
    return f


def _repo(tmp_path: Path) -> KlineRepository:
    return KlineRepository(DataStore(tmp_path))


def _expected_files(base: Path, start: date, end: date) -> list[str]:
    """手工 glob + 区间过滤的参照实现。"""
    out = [
        str(p)
        for p in base.glob("date=*/*.parquet")
        if start <= date.fromisoformat(p.parent.name[len("date="):]) <= end
    ]
    return sorted(out)


# ----------------------------------------------------------------------------
# 1) 枚举路径 == 全量 glob 路径 (结果集完全相等)
# ----------------------------------------------------------------------------


def test_partition_enumeration_matches_full_glob(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-01", "2026-01-05", "2026-02-10", "2026-03-01"):
        _write_partition(base, day)

    start, end = date(2026, 1, 1), date(2026, 2, 28)
    glob = str(base / "**" / "*.parquet")

    enumerated = repo._daily_partition_files(glob, start, end)
    assert enumerated is not None, "区间内存在分区却返回 None"
    expected = _expected_files(base, start, end)

    assert set(enumerated) - set(expected) == set(), "枚举多出文件 (extra)"
    assert set(expected) - set(enumerated) == set(), "枚举漏掉文件 (missing)"
    assert sorted(enumerated) == expected, f"枚举={enumerated} 全量={expected}"


# ----------------------------------------------------------------------------
# 2) 非日期目录 (year=) → 返回 None 触发回退
# ----------------------------------------------------------------------------


def test_returns_none_when_non_date_dir_present(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    _write_partition(base, "2026-01-05")
    # 混入 year= 目录 → 布局不可识别
    year_dir = base / "year=2026"
    year_dir.mkdir(parents=True)
    _write_partition(base, "2026-01-06")  # 再放一个正常分区, 确保不是"空目录"导致的 None

    glob = str(base / "**" / "*.parquet")
    assert repo._daily_partition_files(glob, date(2026, 1, 1), date(2026, 12, 31)) is None


# ----------------------------------------------------------------------------
# 3) 区间内无分区 → 返回 None
# ----------------------------------------------------------------------------


def test_returns_none_when_no_partition_in_range(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    _write_partition(base, "2026-01-05")

    glob = str(base / "**" / "*.parquet")
    # 区间落在已有分区之外
    assert repo._daily_partition_files(glob, date(2026, 6, 1), date(2026, 6, 30)) is None


def test_empty_range_returns_none(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    _write_partition(base, "2026-01-05")

    glob = str(base / "**" / "*.parquet")
    # start > end (空区间): 任何分区都不满足
    assert repo._daily_partition_files(glob, date(2026, 3, 1), date(2026, 1, 1)) is None


# ----------------------------------------------------------------------------
# 4) 跨年区间同时列出两年
# ----------------------------------------------------------------------------


def test_cross_year_range_lists_both_years(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    _write_partition(base, "2025-12-30")
    _write_partition(base, "2026-01-02")

    glob = str(base / "**" / "*.parquet")
    files = repo._daily_partition_files(glob, date(2025, 12, 25), date(2026, 1, 5))
    assert files is not None
    got = sorted(Path(f).parent.name for f in files)
    assert got == ["date=2025-12-30", "date=2026-01-02"]


# ----------------------------------------------------------------------------
# 5) 批量路径与单标路径产出同一数据 (工程师 M-07 等价性)
# ----------------------------------------------------------------------------


def test_scan_daily_batch_uses_partition_enumeration(tmp_path: Path) -> None:
    """``_scan_daily_batch`` 与 ``_scan_daily_symbol`` 对区间内同一数据必须一致。"""
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-05", "2026-01-06", "2026-01-07"):
        _write_partition(base, day, symbol="600000.SH", close=12.3)

    start, end = date(2026, 1, 1), date(2026, 1, 31)
    single = repo._scan_daily_symbol("600000.SH", start, end, None)
    batch = repo._scan_daily_batch(["600000.SH"], start, end, None)

    assert not single.is_empty(), "单标路径无数据 (参照实现失效)"
    assert_frame_equal(
        single.sort(["symbol", "date"]),
        batch.sort(["symbol", "date"]),
        check_row_order=False,
        check_dtypes=False,
    )


def test_scan_daily_batch_matches_concatenated_singles(tmp_path: Path) -> None:
    """多标的: 批量结果 == 各单标结果 concat (覆盖 is_in vs == 的一致性)。"""
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-05", "2026-01-06"):
        _write_partition(base, day, symbol="600000.SH", close=10.0)
        _write_partition(base, day, symbol="000001.SZ", close=20.0)

    start, end = date(2026, 1, 1), date(2026, 1, 31)
    symbols = ["600000.SH", "000001.SZ"]
    batch = repo._scan_daily_batch(symbols, start, end, None)
    singles = pl.concat(
        [repo._scan_daily_symbol(s, start, end, None) for s in symbols],
        how="vertical_relaxed",
    )

    assert_frame_equal(
        singles.sort(["symbol", "date"]),
        batch.sort(["symbol", "date"]),
        check_row_order=False,
        check_dtypes=False,
    )


# ----------------------------------------------------------------------------
# 6) 调用点守卫 (快路径): 扫描器必须真的走分区枚举 —— 结构上可被 V4 变异击穿
# ----------------------------------------------------------------------------
#
# 背景: 上面 #5 的"等价性"断言对「A4 batch 接分区枚举」这类修复**无效** —— 把
# _scan_daily_batch 改回全量 glob, 查询**结果集完全一样** (只是慢 ~30x), 任何
# "两者结果相等"的用例照样绿。故此处不测结果, 改为 **spy 调用点**: 断言扫描器
# 确实调用了 _daily_partition_files。V4 变异后调用次数由 ≥1 变 0, 必然转 RED。
# 不依赖结果等价, 也不依赖计时 (无 flaky)。
#
# 仓内扫描器清单 (已核实): **仅 stock 有 batch 扫描器**
#   _scan_daily_symbol        -> _enriched_glob
#   _scan_daily_batch         -> _enriched_glob   (唯一 batch)
#   _scan_index_daily_symbol  -> _index_enriched_glob
#   _scan_etf_daily_symbol    -> _etf_enriched_glob
# index / etf **无** batch 扫描器, 故不覆盖 —— 非遗漏。


def _spy_partition_enumeration(monkeypatch) -> list[tuple[str, date, date]]:
    """把 KlineRepository._daily_partition_files 换成记录调用的 wrapper (转发原实现)。"""
    calls: list[tuple[str, date, date]] = []
    real = KlineRepository._daily_partition_files

    def spy(self, glob, start, end):
        calls.append((glob, start, end))
        return real(self, glob, start, end)

    monkeypatch.setattr(KlineRepository, "_daily_partition_files", spy)
    return calls


def test_scan_daily_batch_calls_partition_enumeration(tmp_path: Path, monkeypatch) -> None:
    """``_scan_daily_batch`` 必须经 ``_daily_partition_files`` 精确读取区间分区文件。

    V4 变异 (回退全量 glob) 下本调用不发出 -> 断言失败转 RED。依据: 调用次数 1 -> 0。
    """
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-05", "2026-01-06", "2026-02-10"):
        _write_partition(base, day, symbol="600000.SH")

    calls = _spy_partition_enumeration(monkeypatch)
    start, end = date(2026, 1, 1), date(2026, 1, 31)
    repo._scan_daily_batch(["600000.SH"], start, end, None)

    assert calls, "_scan_daily_batch 未调用 _daily_partition_files (回退全量 glob, 快路径失守)"
    assert all(g == repo._enriched_glob for g, _, _ in calls), (
        f"传入的 glob 不是 _enriched_glob: {[g for g, _, _ in calls]}"
    )
    assert all((s, e) == (start, end) for _, s, e in calls), (
        f"传入的区间不正确: {[(s, e) for _, s, e in calls]}"
    )


def test_scan_daily_symbol_calls_partition_enumeration(tmp_path: Path, monkeypatch) -> None:
    """``_scan_daily_symbol`` (batch 的兄弟路径) 同样必须走分区枚举。"""
    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-05", "2026-01-06"):
        _write_partition(base, day, symbol="600000.SH")

    calls = _spy_partition_enumeration(monkeypatch)
    start, end = date(2026, 1, 1), date(2026, 1, 31)
    repo._scan_daily_symbol("600000.SH", start, end, None)

    assert calls, "_scan_daily_symbol 未调用 _daily_partition_files (快路径失守)"
    assert all(g == repo._enriched_glob for g, _, _ in calls)
    assert all((s, e) == (start, end) for _, s, e in calls)


def test_scan_index_daily_symbol_calls_partition_enumeration(tmp_path: Path, monkeypatch) -> None:
    """指数单标扫描器也须走分区枚举 (glob 必须是 ``_index_enriched_glob``)。"""
    repo = _repo(tmp_path)
    base = tmp_path / "kline_index_enriched"
    for day in ("2026-01-05", "2026-01-06"):
        _write_partition(base, day, symbol="000001.SH")

    calls = _spy_partition_enumeration(monkeypatch)
    start, end = date(2026, 1, 1), date(2026, 1, 31)
    repo._scan_index_daily_symbol("000001.SH", start, end, None)

    assert calls, "_scan_index_daily_symbol 未调用 _daily_partition_files"
    assert all(g == repo._index_enriched_glob for g, _, _ in calls), (
        f"传入的 glob 不是 _index_enriched_glob: {[g for g, _, _ in calls]}"
    )


def test_scan_etf_daily_symbol_calls_partition_enumeration(tmp_path: Path, monkeypatch) -> None:
    """ETF 单标扫描器也须走分区枚举 (glob 必须是 ``_etf_enriched_glob``)。"""
    repo = _repo(tmp_path)
    base = tmp_path / "kline_etf_enriched"
    for day in ("2026-01-05", "2026-01-06"):
        _write_partition(base, day, symbol="510300.SH")

    calls = _spy_partition_enumeration(monkeypatch)
    start, end = date(2026, 1, 1), date(2026, 1, 31)
    repo._scan_etf_daily_symbol("510300.SH", start, end, None)

    assert calls, "_scan_etf_daily_symbol 未调用 _daily_partition_files"
    assert all(g == repo._etf_enriched_glob for g, _, _ in calls), (
        f"传入的 glob 不是 _etf_enriched_glob: {[g for g, _, _ in calls]}"
    )


def test_scan_daily_batch_scan_source_is_partition_subset(tmp_path: Path, monkeypatch) -> None:
    """加强 (方案2): scan 的 source 必须是**区间子集文件列表**, 而非全量 glob 字符串。

    与 #6 的调用点 spy 互为独立判别器: 回退全量 glob 后 source 变成 str -> RED。
    """
    from app.tickflow import repository as repository_mod

    repo = _repo(tmp_path)
    base = tmp_path / "kline_daily_enriched"
    for day in ("2026-01-05", "2026-01-06", "2026-02-10"):
        _write_partition(base, day, symbol="600000.SH")
    total_partitions = len(list(base.glob("date=*")))
    assert total_partitions == 3

    captured: list = []
    real_scan = repository_mod.scan_enriched_parquet

    def spy(source, **kwargs):
        captured.append(source)
        return real_scan(source, **kwargs)

    monkeypatch.setattr(repository_mod, "scan_enriched_parquet", spy)

    start, end = date(2026, 1, 1), date(2026, 1, 31)  # 3 个分区里只覆盖 2 个
    repo._scan_daily_batch(["600000.SH"], start, end, None)

    assert captured, "未触发 scan_enriched_parquet"
    source = captured[0]
    assert isinstance(source, list), (
        f"scan source 不是区间文件列表 (回退全量 glob 字符串): {type(source).__name__}"
    )
    assert 0 < len(source) < total_partitions, (
        f"source 不是区间子集: {len(source)} vs 全量 {total_partitions}"
    )

