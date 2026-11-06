"""维表状态派生的边界：只排除有明确证据的标的。"""

from __future__ import annotations

import polars as pl

from app.services import data_health, instrument_status


def _frame() -> pl.DataFrame:
    rows = [
        ("600001.SH", "正常", "2010-01-01"),
        ("600002.SH", "退市测试", "2010-01-01"),
        ("600003.SH", "认购款", "2010-01-01"),
        ("600004.SH", "*ST海航", "2010-01-01"),
        ("600005.SH", "新股", "2026-12-01"),
        ("600006.SH", "长期无数据", "2010-01-01"),
    ]
    return pl.DataFrame(
        {
            "symbol": [row[0] for row in rows],
            "name": [row[1] for row in rows],
            "listing_date": [row[2] for row in rows],
        }
    )


def test_derive_status_only_excludes_clear_cases():
    derived = instrument_status.derive_status(
        _frame(),
        appeared={"600001.SH"},
        latest_day="2026-11-06",
    )
    by_symbol = {row["symbol"]: row for row in derived.iter_rows(named=True)}

    assert by_symbol["600001.SH"]["status"] == "listed"
    assert by_symbol["600001.SH"]["is_tradable"] is True
    assert by_symbol["600002.SH"]["status"] == "delisted"
    assert by_symbol["600002.SH"]["is_tradable"] is False
    assert by_symbol["600003.SH"]["status"] == "placeholder"
    assert by_symbol["600003.SH"]["is_tradable"] is False
    assert by_symbol["600004.SH"]["status"] == "suspended"
    assert by_symbol["600004.SH"]["is_tradable"] is False
    # 未到上市日：listed 但不可交易
    assert by_symbol["600005.SH"]["status"] == "listed"
    assert by_symbol["600005.SH"]["is_tradable"] is False
    # 无明确证据的缺失保持 listed，让覆盖率继续暴露缺口
    assert by_symbol["600006.SH"]["status"] == "listed"
    assert by_symbol["600006.SH"]["is_tradable"] is True

    summary = instrument_status.summarize(derived)
    assert summary["rows"] == 6
    assert summary["tradable"] == 2
    assert summary["excluded"] == 4
    assert summary["status"] == {
        "delisted": 1,
        "listed": 3,
        "placeholder": 1,
        "suspended": 1,
    }


def test_index_does_not_infer_suspension():
    frame = pl.DataFrame({"symbol": ["000001.SH"], "name": ["*ST指数"]})
    derived = instrument_status.derive_status(
        frame, appeared=set(), latest_day="2026-11-06", infer_suspended=False
    )
    assert derived["status"].to_list() == ["listed"]
    assert derived["is_tradable"].to_list() == [True]


def test_index_coverage_marks_observed_source_gaps_untradable():
    frame = pl.DataFrame(
        {
            "symbol": ["000001.SH", "899050.BJ", "000510.SH"],
            "name": ["上证指数", "北证50", "中证A500"],
        }
    )
    derived = instrument_status.derive_index_coverage(
        frame, appeared={"000001.SH"}, provider="fuyao"
    )
    by_symbol = {row["symbol"]: row for row in derived.iter_rows(named=True)}

    assert by_symbol["000001.SH"]["is_tradable"] is True
    assert by_symbol["000001.SH"]["source_coverage"] == "covered"
    # fuyao 插件显式过滤 .BJ
    assert by_symbol["899050.BJ"]["is_tradable"] is False
    assert by_symbol["899050.BJ"]["source_coverage"] == "provider_unsupported"
    # 窗口内从未出现 → 观测到的源缺口
    assert by_symbol["000510.SH"]["is_tradable"] is False
    assert by_symbol["000510.SH"]["source_coverage"] == "no_recent_data"
    # 指数不推导停牌/退市
    assert set(derived["status"].to_list()) == {"listed"}


def test_apply_does_not_derive_without_history(tmp_path):
    """全新部署没有日K分区时，不能把 ST/指数全部标成不可交易。"""
    frame = pl.DataFrame({"symbol": ["600001.SH", "000001.SH"], "name": ["*ST测试", "上证指数"]})

    stock = instrument_status.apply_instrument_status(tmp_path, "stock", frame)
    index = instrument_status.apply_instrument_status(tmp_path, "index", frame, provider="fuyao")

    assert "status" not in stock.columns
    assert "is_tradable" not in index.columns


def test_expected_symbols_prefers_is_tradable(tmp_path):
    base = tmp_path / "instruments"
    base.mkdir()
    pl.DataFrame(
        {
            "symbol": ["600001.SH", "600002.SH", "600003.SH"],
            "name": ["正常", "正常", "正常"],
            "is_tradable": [True, False, True],
        }
    ).write_parquet(base / "instruments.parquet")

    symbols, meta = data_health.expected_symbols(tmp_path, "stock")

    assert symbols == {"600001.SH", "600003.SH"}
    assert meta["raw"] == 3
    assert meta["excluded"] == 1
    assert meta["source"] == "is_tradable"
