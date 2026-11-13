"""`scripts/ops/backfill_ext_ref_close.py` 的 `with_ref_close` 纯函数契约。

两条分支语义不同，且列序是契约（`ref_close` 紧跟 `pre_close`）：

* 股票 ext：ext 帧里**没有** `close`，必须 join `kline_daily.close` 后用
  `close / (1 + pct_chg/100)` 反推交易所除权参考价；
* ETF ext：`pre_close` 本身就是交易所参考价，直接复制 —— 不能走 pct_chg 反推
  （1 元面值 ETF 的 pct_chg 只有 2 位小数，反推出来全是取整噪声，
  见 `app/core_rules/ref_price.py` 模块 docstring）。
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.core_rules import ref_price as core_rp

ROOT = Path(__file__).resolve().parents[2]
_PATH = ROOT / "scripts" / "ops" / "backfill_ext_ref_close.py"


def _load():
    spec = importlib.util.spec_from_file_location(
        "backfill_ext_ref_close_under_test", _PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def _ext_frame() -> pl.DataFrame:
    """ext 分区的典型列序：pre_close 在 date 之后、pct_chg 在 turnover 之后。"""
    return pl.DataFrame(
        {
            "symbol": ["600519.SH", "000001.SZ"],
            "date": [date(2026, 11, 12)] * 2,
            "pre_close": [100.0, 10.0],
            "turnover": [1.0, 2.0],
            "pct_chg": [10.0, -100.0],  # 第二行分母为 0 → ref_close 不可计算
            "source": ["test", "test"],
        }
    )


def test_etf_branch_copies_pre_close():
    ext = _ext_frame()

    out = mod.with_ref_close(ext, etf=True)

    assert out["ref_close"].to_list() == [100.0, 10.0]


def test_etf_branch_does_not_use_pct_chg():
    """ETF 的 pct_chg 列存在也不能被反推覆盖（1 元面值的取整噪声）。"""
    ext = pl.DataFrame(
        {
            "symbol": ["510300.SH"],
            "date": [date(2026, 11, 12)],
            "pre_close": [4.0],
            "pct_chg": [0.25],
            "close": [4.01],
        }
    )

    out = mod.with_ref_close(ext, etf=True)

    assert out["ref_close"].to_list() == [4.0]


def test_stock_branch_joins_daily_close_and_derives_ref_close():
    ext = _ext_frame()
    daily = pl.DataFrame(
        {
            "symbol": ["600519.SH", "000001.SZ"],
            "date": [date(2026, 11, 12)] * 2,
            "close": [110.0, 10.0],
        }
    )

    out = mod.with_ref_close(ext, etf=False, daily=daily)

    # 110 / (1 + 10/100) = 100；第二行 pct_chg=-100 → 分母 0 → null
    ref = out["ref_close"].to_list()
    assert ref[0] == pytest.approx(100.0)
    assert ref[1] is None
    # 中间列 _close 不能泄漏到出参
    assert "_close" not in out.columns


def test_stock_branch_unmatched_symbol_is_null_not_fabricated():
    ext = _ext_frame()
    daily = pl.DataFrame(
        {
            "symbol": ["600519.SH"],  # 缺 000001.SZ
            "date": [date(2026, 11, 12)],
            "close": [110.0],
        }
    )

    out = mod.with_ref_close(ext, etf=False, daily=daily)

    ref = out["ref_close"].to_list()
    assert ref[0] == pytest.approx(100.0)
    assert ref[1] is None


@pytest.mark.parametrize("daily", [None, pl.DataFrame()])
def test_stock_branch_without_daily_raises_value_error(daily):
    with pytest.raises(ValueError, match="kline_daily"):
        mod.with_ref_close(_ext_frame(), etf=False, daily=daily)


def test_ref_close_is_inserted_immediately_after_pre_close():
    """列序是契约：`ref_close` 紧跟 `pre_close`，其它列相对顺序不变。"""
    ext = _ext_frame()
    daily = pl.DataFrame(
        {
            "symbol": ["600519.SH", "000001.SZ"],
            "date": [date(2026, 11, 12)] * 2,
            "close": [110.0, 10.0],
        }
    )

    for out in (
        mod.with_ref_close(ext, etf=True),
        mod.with_ref_close(ext, etf=False, daily=daily),
    ):
        assert out.columns == [
            "symbol", "date", "pre_close", "ref_close",
            "turnover", "pct_chg", "source",
        ]


def test_ref_close_appended_when_pre_close_absent():
    """没有 pre_close 时追加到末尾（既有兜底行为，不是插入位置契约）。"""
    ext = pl.DataFrame(
        {
            "symbol": ["600519.SH"],
            "date": [date(2026, 11, 12)],
            "pct_chg": [0.0],
        }
    )
    daily = pl.DataFrame(
        {"symbol": ["600519.SH"], "date": [date(2026, 11, 12)], "close": [10.0]}
    )

    out = mod.with_ref_close(ext, etf=False, daily=daily)

    assert out.columns == ["symbol", "date", "pct_chg", "ref_close"]
    assert out["ref_close"].to_list() == [10.0]


def test_uses_core_rules_ref_price_not_upstream_copy():
    """收敛钉子：脚本必须用 `core_rules.ref_price` 的向量化实现，而不是上游副本。"""
    from app import price_limits as upstream

    assert mod.polars_exchange_ref_close is core_rp.polars_exchange_ref_close
    assert mod.polars_exchange_ref_close is not upstream.polars_exchange_ref_close
