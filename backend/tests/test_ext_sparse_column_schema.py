# -*- coding: utf-8 -*-
"""扩展表稀疏列的 schema 推断回归测试（2026-11-02）。

背景：`rows_to_parquet` 用 `pl.DataFrame(rows)` 构造，polars 默认只扫前
`infer_schema_length=100` 行推断列类型。若某列在首 100 行恰好全 null，
会被推断成 `Null` 类型，之后遇到真实值直接抛：

    could not append value: 1.0 of type: f64 to the builder

整批写入失败。2026-11-02 用 eltdx 回补 2016-2026 涨停明细时实测撞上：
2516 个交易日里 11 天丢批（如 2024-10-08 有 2428 行，其中
`limit_reason_extra` 只有 3 行非空）。修复是把推断长度设为 None（扫全量）。
"""

from __future__ import annotations

import sys
from pathlib import Path

import polars as pl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.ext_data import (  # noqa: E402
    ExtConfig,
    ExtField,
    rows_to_parquet,
)


def _config() -> ExtConfig:
    return ExtConfig(
        id="ext_sparse_probe",
        label="稀疏列探针",
        mode="timeseries",
        fields=[
            ExtField("symbol", "string", "代码"),
            ExtField("name", "string", "名称"),
            ExtField("board_level", "int", "连板数"),
            ExtField("extra", "string", "补充"),
            ExtField("rate", "float", "成功率"),
        ],
    )


def test_sparse_columns_after_null_head_do_not_drop_batch(tmp_path: Path):
    """首 100 行全 null 的列，后面出现真实值 —— 必须能写入，而不是整批失败。"""
    rows: list[dict] = []
    # 前 600 行：稀疏列全是 None（模拟「大部分股票没有涨停原因」）
    for i in range(600):
        rows.append(
            {"symbol": f"{600000 + i}.SH", "name": f"股{i}",
             "board_level": None, "extra": None, "rate": None}
        )
    # 后 12 行：稀疏列有真实值，类型各不相同
    for i in range(12):
        rows.append(
            {"symbol": f"{601000 + i}.SH", "name": f"妖{i}",
             "board_level": 3, "extra": "资产重组", "rate": 0.125}
        )

    n = rows_to_parquet(rows, _config(), tmp_path)
    assert n == 612

    df = pl.read_parquet(_only_partition(tmp_path))
    assert df.height == 612
    # 类型必须按真实值推断，而不是退化成 Null
    assert df["board_level"].dtype == pl.Int64
    assert df["rate"].dtype == pl.Float64
    assert df["extra"].dtype == pl.String
    # 值也要对
    assert df["board_level"].drop_nulls().unique().to_list() == [3]
    assert df["rate"].drop_nulls().unique().to_list() == [0.125]


def _only_partition(tmp_path: Path) -> Path:
    """定位写入的分区文件 —— 分区名是「今天」，测试里不硬编码日期。"""
    parts = sorted(
        (tmp_path / "ext_data" / "ext_sparse_probe" / "timeseries").glob(
            "date=*/part.parquet"
        )
    )
    assert len(parts) == 1, f"期望恰好一个分区, 实际: {parts}"
    return parts[0]


def test_all_null_column_still_writes(tmp_path: Path):
    """整列全 null 也不能炸 —— 例如某天所有行都没有 success_rate。"""
    rows = [{"symbol": f"{600000 + i}.SH", "name": f"股{i}",
             "board_level": None, "extra": None, "rate": None}
            for i in range(300)]
    assert rows_to_parquet(rows, _config(), tmp_path) == 300


def test_polars_default_would_fail_here():
    """守住前提：证明这个测试场景确实会触发 polars 的默认推断缺陷。
    若哪天 polars 改了默认行为，这条会失败并提醒我们重新评估修复是否还需要。"""
    rows = [{"a": None} for _ in range(600)] + [{"a": 1.0}]
    with pytest.raises(pl.exceptions.ComputeError):
        pl.DataFrame(rows)
