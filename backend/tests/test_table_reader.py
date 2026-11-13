"""`services/table_reader.read_table` 的契约测试（阶段 2 读路径收敛）。

这份测试要钉住四件事，每件都对应一次真实故障：

1. **流式落盘命名**：分区首写落 `part-stream-{i}.parquet`，只认 `part.parquet`
   会把最新一天当成「无数据」（2026-11-09 实测）。
2. **三代 schema**：`kline_daily_ext` 有 13/16/17 列三代，跨分区读缺列必须补
   NULL 而不是抛错、也不能静默只取第一个文件的列（后者会让 `turnover` 消失）。
3. **分层路由**：canonical 有该日 → live 同日失效；canonical 没有 → live 补齐。
4. **列名拼错要抛错**：静默返回全 NULL 列比抛错难查得多。
"""
from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.services.table_reader import read_table

D = date.fromisoformat


def _daily(day: str, symbol: str, close: float, **extra) -> pl.DataFrame:
    row = {
        "symbol": symbol,
        "date": D(day),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1.0,
        "amount": 1.0,
    }
    row.update(extra)
    return pl.DataFrame([row])


def _put(root, table: str, day: str, frame: pl.DataFrame, name: str = "part.parquet"):
    d = root / table / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(d / name)


# ---------------------------------------------------------------- 流式命名


def test_reads_stream_named_partition_files(tmp_path):
    """首写落 part-stream-0.parquet 的分区必须能读到，不能当成空分区。"""
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 10.0),
         name="part-stream-0.parquet")

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df.height == 1
    assert df["close"].to_list() == [10.0]


def test_reads_both_naming_schemes_in_same_partition(tmp_path):
    """同一分区里 stream 与 canonical 文件并存时两份都要读到。"""
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 10.0),
         name="part-stream-0.parquet")
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "B", 20.0))

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert sorted(df["symbol"].to_list()) == ["A", "B"]


# ---------------------------------------------------------------- 三代 schema


def test_missing_columns_across_generations_are_null_not_error(tmp_path):
    """老分区缺 turnover/ref_close，读这两列必须补 NULL 而不是抛 ColumnNotFoundError。"""
    old = pl.DataFrame({
        "symbol": ["A"], "date": [D("2000-06-13")],
        "pre_close": [1.0], "pct_chg": [0.5], "amplitude": [2.0], "is_st": [False],
        "vol_ratio": [1.0], "total_share": [100], "float_share": [100],
        "total_mv": [1000], "float_mv": [1000], "pe_ttm": [10.0], "pb": [1.0],
    })
    new = pl.DataFrame({
        "symbol": ["A"], "date": [D("2026-11-12")],
        "pre_close": [2.0], "ref_close": [2.0], "turnover": [3.0], "pct_chg": [0.5],
        "amplitude": [2.0], "is_st": [False], "vol_ratio": [1.0], "total_share": [100],
        "float_share": [100], "total_mv": [1000], "float_mv": [1000], "pe_ttm": [10.0],
        "pb": [1.0], "volume_hand": [5.0], "source": ["axdata"],
    })
    _put(tmp_path, "kline_daily_ext", "2000-06-13", old)
    _put(tmp_path, "kline_daily_ext", "2026-11-12", new)

    df = read_table("kline_daily_ext", "2000-06-13", "2026-11-12",
                    columns=["date", "turnover", "ref_close"], data_dir=tmp_path)

    by_date = {r["date"]: r for r in df.to_dicts()}
    assert by_date[D("2000-06-13")]["turnover"] is None
    assert by_date[D("2000-06-13")]["ref_close"] is None
    assert by_date[D("2026-11-12")]["turnover"] == 3.0
    assert by_date[D("2026-11-12")]["ref_close"] == 2.0


def test_newer_columns_are_not_silently_dropped(tmp_path):
    """不给显式 schema 时 polars 只取第一个文件的列 —— 这里钉住它不会发生。"""
    _put(tmp_path, "kline_daily_ext", "2000-06-13", pl.DataFrame({
        "symbol": ["A"], "date": [D("2000-06-13")], "pre_close": [1.0],
    }))
    _put(tmp_path, "kline_daily_ext", "2026-11-12", pl.DataFrame({
        "symbol": ["A"], "date": [D("2026-11-12")], "pre_close": [2.0], "turnover": [3.0],
    }))

    df = read_table("kline_daily_ext", "2000-06-13", "2026-11-12", data_dir=tmp_path)

    assert "turnover" in df.columns
    assert df.filter(pl.col("date") == D("2026-11-12"))["turnover"].to_list() == [3.0]


# ---------------------------------------------------------------- 分层路由


def test_auto_prefers_canonical_and_fills_gap_from_live(tmp_path):
    """canonical 已发布的日期用 canonical；只有 live 的日期用 live。"""
    _put(tmp_path, "kline_daily", "2026-11-11", _daily("2026-11-11", "A", 11.0))
    _put(tmp_path, "kline_daily_live", "2026-11-11", _daily("2026-11-11", "A", 99.0))
    _put(tmp_path, "kline_daily_live", "2026-11-12", _daily("2026-11-12", "A", 12.0))

    df = read_table("kline_daily", "2026-11-11", "2026-11-12", data_dir=tmp_path)

    by_date = {r["date"]: r["close"] for r in df.to_dicts()}
    assert by_date[D("2026-11-11")] == 11.0, "canonical 已发布的日期不得被 live 覆盖"
    assert by_date[D("2026-11-12")] == 12.0, "canonical 缺的日期必须由 live 补齐"


def test_canonical_phase_ignores_live(tmp_path):
    _put(tmp_path, "kline_daily", "2026-11-11", _daily("2026-11-11", "A", 11.0))
    _put(tmp_path, "kline_daily_live", "2026-11-12", _daily("2026-11-12", "A", 12.0))

    df = read_table("kline_daily", "2026-11-11", "2026-11-12",
                    phase="canonical", data_dir=tmp_path)

    assert df.height == 1
    assert df["date"].to_list() == [D("2026-11-11")]


def test_live_phase_reads_only_live(tmp_path):
    _put(tmp_path, "kline_daily", "2026-11-11", _daily("2026-11-11", "A", 11.0))
    _put(tmp_path, "kline_daily_live", "2026-11-12", _daily("2026-11-12", "A", 12.0))

    df = read_table("kline_daily", "2026-11-11", "2026-11-12",
                    phase="live", data_dir=tmp_path)

    assert df["date"].to_list() == [D("2026-11-12")]


def test_unknown_phase_raises(tmp_path):
    with pytest.raises(ValueError, match="未知数据阶段"):
        read_table("kline_daily", phase="realtime", data_dir=tmp_path)


# ---------------------------------------------------------------- 边界与错误


def test_date_range_is_inclusive_on_both_ends(tmp_path):
    for day in ("2026-11-09", "2026-11-10", "2026-11-11"):
        _put(tmp_path, "kline_daily", day, _daily(day, "A", 1.0))

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df["date"].to_list() == [D("2026-11-10")]


def test_accepts_iso_string_bounds(tmp_path):
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df.height == 1


def test_missing_table_returns_empty_frame(tmp_path):
    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df.is_empty()


def test_missing_columns_returns_named_empty_frame(tmp_path):
    """空结果也带列名，避免调用方 `.select()` 时才炸。"""
    df = read_table("kline_daily", "2026-11-10", "2026-11-10",
                    columns=["symbol", "close"], data_dir=tmp_path)

    assert df.is_empty()
    assert df.columns == ["symbol", "close"]


def test_unknown_column_raises_instead_of_returning_null(tmp_path):
    """列名拼错要抛错 —— 静默全 NULL 列比抛错难查得多。"""
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))

    with pytest.raises(ValueError, match="不存在列"):
        read_table("kline_daily", "2026-11-10", "2026-11-10",
                   columns=["symbol", "clsoe"], data_dir=tmp_path)


def test_rows_are_sorted_by_symbol_then_date(tmp_path):
    _put(tmp_path, "kline_daily", "2026-11-10", pl.concat([
        _daily("2026-11-10", "B", 2.0), _daily("2026-11-10", "A", 1.0),
    ]))

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df["symbol"].to_list() == ["A", "B"]


def test_single_file_table_is_read_without_date_partitions(tmp_path):
    """单文件表（adj_factor 的 all.parquet）没有 date= 分区，也要能读。"""
    d = tmp_path / "adj_factor"
    d.mkdir(parents=True)
    pl.DataFrame({
        "symbol": ["A"], "trade_date": [D("2026-11-12")], "ex_factor": [1.0],
        "dividend": [0.0], "bonus": [0.0], "allot": [0.0], "allot_price": [0.0],
        "prev_close": [10.0],
    }).write_parquet(d / "all.parquet")

    df = read_table("adj_factor", data_dir=tmp_path)

    assert df.height == 1
    assert df["ex_factor"].to_list() == [1.0]


def test_non_date_partition_dirs_are_skipped(tmp_path):
    """出现非 date= 目录（布局漂移）时跳过而不是崩掉。"""
    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))
    (tmp_path / "kline_daily" / "year=2026").mkdir()

    df = read_table("kline_daily", "2026-11-10", "2026-11-10", data_dir=tmp_path)

    assert df.height == 1


def test_unregistered_table_is_read_without_a_contract(tmp_path):
    """未在 schema_registry 登记的表（如 `depth5`）也要能读。

    契约只声明「受管的表」；`depth5` 这类旁路表没有契约，但盘上是标准
    `date=/part*.parquet` 布局。`read_table` 的 docstring 承诺按 canonical_only
    处理并 WARN，所以这里必须靠 `_probe_schema` 探测列，而不是抛 KeyError。
    """
    _put(tmp_path, "depth5", "2026-11-12", pl.DataFrame({
        "symbol": ["A"], "sealed_up": [True], "ask1_vol": [10],
    }))

    df = read_table("depth5", "2026-11-12", "2026-11-12", data_dir=tmp_path)

    assert df.height == 1
    assert set(df.columns) >= {"symbol", "sealed_up", "ask1_vol"}


# ---------------------------------------------------------------- available_days


def test_available_days_skips_dirs_without_data_files(tmp_path):
    """建了目录但一个 part 文件都没有 ⇒ 不算「这天有数据」。

    这是健康检查的假阴性来源：按目录名计数会把失败写入当成数据已到。
    """
    from app.services.table_reader import available_days

    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))
    (tmp_path / "kline_daily" / "date=2026-11-11").mkdir()  # 空壳目录
    _put(tmp_path, "kline_daily", "2026-11-12", _daily("2026-11-12", "A", 1.0),
         name="part-stream-0.parquet")

    assert available_days("kline_daily", data_dir=tmp_path) == ["2026-11-10", "2026-11-12"]


def test_available_days_respects_bounds_and_skips_bad_names(tmp_path):
    from app.services.table_reader import available_days

    for day in ("2026-11-09", "2026-11-10", "2026-11-11"):
        _put(tmp_path, "kline_daily", day, _daily(day, "A", 1.0))
    (tmp_path / "kline_daily" / "date=not-a-date").mkdir()

    assert available_days("kline_daily", "2026-11-10", "2026-11-10",
                          data_dir=tmp_path) == ["2026-11-10"]
    assert available_days("kline_daily", start="2026-11-10",
                          data_dir=tmp_path) == ["2026-11-10", "2026-11-11"]


def test_available_days_returns_empty_for_missing_table(tmp_path):
    from app.services.table_reader import available_days

    assert available_days("kline_daily", data_dir=tmp_path) == []


def test_latest_available_day_skips_empty_shell_and_respects_cutoff(tmp_path):
    from app.services.table_reader import latest_available_day

    for day in ("2026-11-10", "2026-11-11"):
        _put(tmp_path, "kline_daily", day, _daily(day, "A", 1.0))
    (tmp_path / "kline_daily" / "date=2026-11-12").mkdir()  # 空壳

    assert latest_available_day("kline_daily", data_dir=tmp_path) == "2026-11-11"
    assert latest_available_day("kline_daily", on_or_before="2026-11-10",
                                data_dir=tmp_path) == "2026-11-10"


def test_latest_available_day_gives_up_after_max_probe(tmp_path):
    """尾部连续空壳超过 max_probe 就放弃，不做全量扫描。"""
    from app.services.table_reader import latest_available_day

    _put(tmp_path, "kline_daily", "2026-11-01", _daily("2026-11-01", "A", 1.0))
    for i in range(5):
        (tmp_path / "kline_daily" / f"date=2026-11-0{2 + i}").mkdir()

    assert latest_available_day("kline_daily", max_probe=3, data_dir=tmp_path) is None
    assert latest_available_day("kline_daily", max_probe=10, data_dir=tmp_path) == "2026-11-01"


def test_partition_day_names_does_not_require_data_files(tmp_path):
    """目录名枚举只回答「有哪些 date= 目录」，不做 listdir 验证（性能口径）。"""
    from app.services.table_reader import partition_day_names

    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))
    (tmp_path / "kline_daily" / "date=2026-11-11").mkdir()
    (tmp_path / "kline_daily" / "year=2026").mkdir()

    assert partition_day_names("kline_daily", data_dir=tmp_path) == ["2026-11-10", "2026-11-11"]
    assert partition_day_names("kline_daily", data_dir=tmp_path,
                               descending=True) == ["2026-11-11", "2026-11-10"]


# ---------------------------------------------------------------- partition_files


def test_partition_files_returns_actual_files_per_day(tmp_path):
    """逐分区处理用 `partition_files`：给的是真实文件，不是拼出来的约定路径。"""
    from app.services.table_reader import partition_files

    _put(tmp_path, "kline_daily", "2026-11-10", _daily("2026-11-10", "A", 1.0))
    # 首写分区只有 part-stream-0.parquet —— 拼 part.parquet 的写法会整个漏掉
    _put(tmp_path, "kline_daily", "2026-11-11", _daily("2026-11-11", "A", 2.0),
         name="part-stream-0.parquet")
    (tmp_path / "kline_daily" / "date=2026-11-12").mkdir()  # 空壳，不算一天

    out = partition_files("kline_daily", data_dir=tmp_path)

    assert [day for day, _ in out] == ["2026-11-10", "2026-11-11"]
    assert [p.name for _, files in out for p in files] == ["part.parquet", "part-stream-0.parquet"]
    assert all(p.is_file() for _, files in out for p in files)


def test_partition_files_respects_bounds_and_missing_table(tmp_path):
    from app.services.table_reader import partition_files

    for day in ("2026-11-09", "2026-11-10", "2026-11-11"):
        _put(tmp_path, "kline_daily", day, _daily(day, "A", 1.0))

    assert [d for d, _ in partition_files("kline_daily", "2026-11-10", "2026-11-10",
                                          data_dir=tmp_path)] == ["2026-11-10"]
    assert partition_files("nope", data_dir=tmp_path) == []
