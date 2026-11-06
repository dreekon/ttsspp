"""权威涨跌停价回填脚本的合并语义（纯函数，不连网关）。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path

import polars as pl
import pytest

ROOT = Path(__file__).resolve().parents[2]
_PATH = ROOT / "scripts" / "ops" / "backfill_price_limits.py"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_price_limits_under_test", _PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def test_to_eltdx_code():
    assert mod.to_eltdx_code("600519.SH") == "sh600519"
    assert mod.to_eltdx_code("000001.SZ") == "sz000001"
    assert mod.to_eltdx_code("920000.BJ") == "bj920000"


def test_no_price_limit_uses_pipeline_sentinel():
    row = mod.normalize_limit_row(
        {"symbol": "001381.SZ", "limit_status": "no_price_limit", "limit_up": None}
    )
    assert row["limit_up"] == mod.NO_LIMIT_SENTINEL
    assert row["limit_down"] == mod.NO_LIMIT_SENTINEL
    assert mod.has_real_price(row) is False
    # 正常价不算哨兵
    assert mod.has_real_price({"limit_up": 12.8}) is True


def test_merge_limits_uses_new_value_and_keeps_existing_on_null():
    instruments = pl.DataFrame(
        {
            "symbol": ["600519.SH", "000001.SZ"],
            "limit_up": [None, 12.0],
            "limit_down": [None, 10.0],
        }
    )
    rows = [
        {"symbol": "600519.SH", "limit_up": 110.0, "limit_down": 90.0},
        {"symbol": "000001.SZ", "limit_up": None, "limit_down": None},
    ]

    merged = mod.merge_limits(instruments, rows, date(2026, 11, 6))
    by_symbol = {r["symbol"]: r for r in merged.to_dicts()}

    assert by_symbol["600519.SH"]["limit_up"] == pytest.approx(110.0)
    assert by_symbol["600519.SH"]["limit_down"] == pytest.approx(90.0)
    # 新值为 null 时保留已有值，不能冲掉
    assert by_symbol["000001.SZ"]["limit_up"] == pytest.approx(12.0)
    assert by_symbol["000001.SZ"]["limit_down"] == pytest.approx(10.0)
    assert merged["as_of"].to_list() == [date(2026, 11, 6)] * 2
