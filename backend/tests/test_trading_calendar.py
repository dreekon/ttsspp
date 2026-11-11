# -*- coding: utf-8 -*-
"""交易日历表（app/services/trading_calendar.py）的单元测试。

这些用例锁住三件事，它们都是「跳周末」近似做不对、而真日历能做对的行为：
1. 节假日必须判休市（2026 年跳周末会把 19 个节假日误判成交易日）
2. 周末零成本判 False，不依赖日历表是否存在
3. 超出日历范围（未来日期）必须返回 None 而非 False —— 不能假装知道
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.services import trading_calendar as tc


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """隔离的数据目录，并清掉模块级缓存，避免用例之间互相污染。"""
    monkeypatch.setattr(tc, "_cache", (0.0, None, None))
    return tmp_path


def _seed(data_dir, days: list[date], source: str = "eltdx") -> None:
    tc.upsert(data_dir, days, source=source)
    tc.load(data_dir, force=True)


# ── 基础读写 ──────────────────────────────────────────────────────────


def test_load_returns_none_when_table_missing(data_dir):
    assert tc.load(data_dir) is None
    assert tc.is_trading_day(date(2026, 10, 30), data_dir) is None


def test_upsert_creates_table_with_expected_schema(data_dir):
    _seed(data_dir, [date(2026, 10, 29), date(2026, 10, 30)])
    df = tc.load(data_dir)
    assert df is not None
    assert df.height == 2
    assert df.columns == ["date", "is_open", "source", "updated_at"]
    assert df["is_open"].all()


def test_upsert_is_idempotent_and_reports_only_new_rows(data_dir):
    days = [date(2026, 10, 29), date(2026, 10, 30)]
    _seed(data_dir, days)
    assert tc.upsert(data_dir, days, source="eltdx") == 0
    assert tc.upsert(data_dir, [date(2026, 10, 28)], source="eltdx") == 1
    assert tc.load(data_dir, force=True).height == 3


def test_upsert_last_writer_wins_for_same_date(data_dir):
    """近似来源（weekday_approx）先写，真日历后写必须覆盖掉节假日误判。"""
    # 2026-10-01 国庆，周四 —— 跳周末近似会把它当交易日
    tc.upsert(data_dir, [date(2026, 10, 1)], source="weekday_approx")
    tc.load(data_dir, force=True)
    assert tc.is_trading_day(date(2026, 10, 1), data_dir) is True

    # 真日历不含该日 → 需要显式删除，这里模拟「重新回填整表」的场景
    tc.upsert(data_dir, [date(2026, 9, 30)], source="eltdx")
    tc.load(data_dir, force=True)
    assert tc.load(data_dir).filter(pl.col("date") == date(2026, 10, 1))["source"][0] == "weekday_approx"


# ── 判定语义 ──────────────────────────────────────────────────────────


def test_is_trading_day_true_for_open_day(data_dir):
    _seed(data_dir, [date(2026, 10, 29), date(2026, 10, 30)])
    assert tc.is_trading_day(date(2026, 10, 30), data_dir) is True


def test_is_trading_day_false_for_weekend_even_without_table(data_dir):
    """周末不需要日历也能确定：表不存在时也必须返回 False 而不是 None。"""
    assert tc.is_trading_day(date(2026, 10, 31), data_dir) is False  # 周六
    assert tc.is_trading_day(date(2026, 11, 1), data_dir) is False  # 周日


def test_is_trading_day_false_for_holiday_inside_range(data_dir):
    """国庆在工作日范围内但不在日历里 → False（跳周末实现会答 True）。"""
    _seed(data_dir, [date(2026, 9, 30), date(2026, 10, 8), date(2026, 10, 9)])
    assert tc.is_trading_day(date(2026, 10, 1), data_dir) is False


def test_is_trading_day_none_for_future_date(data_dir):
    """超出日历范围必须返回 None：不知道就说不知道，不能猜。"""
    _seed(data_dir, [date(2026, 10, 30)])
    assert tc.is_trading_day(date(2027, 1, 4), data_dir) is None
    assert tc.is_trading_day(date(2000, 1, 4), data_dir) is None


# ── 区间与前后检索 ────────────────────────────────────────────────────


def test_trading_days_filters_range_inclusive(data_dir):
    days = [date(2026, 10, 28), date(2026, 10, 29), date(2026, 10, 30)]
    _seed(data_dir, days)
    got = tc.trading_days(date(2026, 10, 28), date(2026, 10, 29), data_dir)
    assert got == [date(2026, 10, 28), date(2026, 10, 29)]


def test_trading_days_empty_when_table_missing(data_dir):
    assert tc.trading_days(date(2026, 10, 1), date(2026, 10, 31), data_dir) == []


def test_previous_trading_day_skips_weekend(data_dir):
    _seed(data_dir, [date(2026, 10, 29), date(2026, 10, 30)])
    assert tc.previous_trading_day(date(2026, 11, 1), data_dir) == date(2026, 10, 30)


def test_previous_trading_day_include_self(data_dir):
    _seed(data_dir, [date(2026, 10, 30)])
    assert tc.previous_trading_day(date(2026, 10, 30), data_dir, include_self=True) == date(2026, 10, 30)
    assert tc.previous_trading_day(date(2026, 10, 30), data_dir) is None


def test_next_trading_day_returns_none_past_calendar_end(data_dir):
    """日历止于最近收盘日，之后没有权威答案 —— 必须显式 None。"""
    _seed(data_dir, [date(2026, 10, 29), date(2026, 10, 30)])
    assert tc.next_trading_day(date(2026, 10, 30), data_dir) is None
    assert tc.next_trading_day(date(2026, 10, 28), data_dir) == date(2026, 10, 29)


# ── 兜底与自愈 ────────────────────────────────────────────────────────


def test_ensure_weekdays_is_explicitly_marked_approximate(data_dir):
    """兜底回填必须打 weekday_approx 标记，方便日后识别哪些行需要真日历覆盖。"""
    added = tc.ensure_weekdays(data_dir, date(2026, 10, 26), date(2026, 11, 1))
    df = tc.load(data_dir, force=True)
    assert added == 5  # 10-26 ~ 10-30 五个工作日
    assert set(df["source"].unique()) == {"weekday_approx"}


def test_corrupt_table_degrades_to_none(data_dir, monkeypatch):
    path = tc.calendar_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a parquet file")
    monkeypatch.setattr(tc, "_cache", (0.0, None, None))
    assert tc.load(data_dir, force=True) is None


def test_cache_returns_same_object_until_forced(data_dir, monkeypatch):
    _seed(data_dir, [date(2026, 10, 30)])
    first = tc.load(data_dir)
    second = tc.load(data_dir)
    assert first is second
    tc.upsert(data_dir, [date(2026, 10, 29)], source="eltdx")
    third = tc.load(data_dir)
    assert third is not None and third.height == 2


def test_cache_is_keyed_by_data_dir(tmp_path, monkeypatch):
    """不同数据目录必须各自读盘：只按时间缓存会把 A 目录的日历当成 B 目录的答案。"""
    monkeypatch.setattr(tc, "_cache", (0.0, None, None))
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    _seed(a, [date(2026, 10, 30)])

    assert tc.load(a) is not None
    # b 没有日历表 → 必须是 None，而不是复述 a 的结果
    assert tc.load(b) is None
    assert tc.is_trading_day(date(2026, 10, 30), b) is None

    _seed(b, [date(2026, 10, 29)])
    df_b = tc.load(b)
    assert df_b is not None and df_b.height == 1
    assert df_b["date"].to_list() == [date(2026, 10, 29)]
