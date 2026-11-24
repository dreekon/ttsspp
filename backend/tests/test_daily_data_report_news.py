"""每日数据检查的新闻链路体检 (scripts/daily_data_report.py::news_pipeline_probe)。

背景: 2026-11-19/11-20 采集正常但入库 401 静默失败, 表停在 11-18 两天没人发现。
这里锁住「采集有产物、表没跟上」必须被体检出来, 且能判断是否可直接补。
"""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

import pytest


def _load_report_module():
    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "daily_data_report_under_test", root / "scripts" / "daily_data_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def report(tmp_path, monkeypatch):
    mod = _load_report_module()
    monkeypatch.setattr(mod, "TSP_HOME", str(tmp_path))
    monkeypatch.setattr(mod, "DATA_DIR", tmp_path / "data")
    return mod


def _write_partition(root: Path, table: str, day: str, *, nested: bool = True) -> None:
    sub = root / table / ("timeseries" if nested else "") / f"date={day}"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / "part-0.parquet").write_bytes(b"x")


def _write_seg(root: Path, day: str) -> None:
    seg = root / "scripts" / "trading" / "news" / "raw" / "seg"
    seg.mkdir(parents=True, exist_ok=True)
    (seg / f"{day}_2221.json").write_text("{}", encoding="utf-8")


def test_gap_reported_when_segments_exist_but_table_lags(report, tmp_path):
    root = tmp_path
    for day in ("2026-11-17", "2026-11-18"):
        _write_partition(root / "data", "kline_index_daily", day, nested=False)
    for day in ("2026-11-17", "2026-11-18"):
        _write_partition(root / "data", "ext_data/news_feed", day)
        _write_partition(root / "data", "ext_data/news_count", day)
    # 11-19/11-20 是采集有产物、但两张表都没跟上的两天 (复刻 2026-11-19 事故)
    for day in ("2026-11-19", "2026-11-20"):
        _write_seg(root, day)
    # 体检日取市场最新交易日 (11-20): 盘前/盘中巡检时本地日K还没写当日分区
    for day in ("2026-11-19", "2026-11-20"):
        _write_partition(root / "data", "kline_index_daily", day, nested=False)

    out = report.news_pipeline_probe(date(2026, 11, 20))
    assert out["seg_today"] == 1
    assert out["tables"]["news_feed"] == {"last": "2026-11-18", "gap": True}
    assert out["tables"]["news_count"] == {"last": "2026-11-18", "gap": False}
    # 两张表一起断更时, news_count 落后于 news_feed 同样断更, 只报一条根因, 不重复刷屏
    assert len(out["missing"]) == 1
    assert "落后 2 个交易日" in out["missing"][0]
    assert "2 天有 seg 文件可直接补" in out["missing"][0]


def test_count_lag_reported_when_feed_is_current(report, tmp_path):
    """只断下游聚合时, news_count 自己要被报出来 (对标 news_feed 而不是报"与上游同日")。"""
    root = tmp_path
    for day in ("2026-11-18", "2026-11-19", "2026-11-20"):
        _write_partition(root / "data", "kline_index_daily", day, nested=False)
        _write_partition(root / "data", "ext_data/news_feed", day)
    for day in ("2026-11-18", "2026-11-19"):
        _write_partition(root / "data", "ext_data/news_count", day)

    out = report.news_pipeline_probe(date(2026, 11, 20))
    assert out["tables"]["news_feed"] == {"last": "2026-11-20", "gap": False}
    assert out["tables"]["news_count"] == {"last": "2026-11-19", "gap": True}
    assert len(out["missing"]) == 1
    assert "news_count" in out["missing"][0]
    assert "上游 news_feed 最新 2026-11-20" in out["missing"][0]


def test_no_gap_when_table_has_today(report, tmp_path):
    root = tmp_path
    _write_partition(root / "data", "kline_index_daily", "2026-11-20", nested=False)
    _write_partition(root / "data", "ext_data/news_feed", "2026-11-20")
    _write_partition(root / "data", "ext_data/news_count", "2026-11-20")
    _write_seg(root, "2026-11-20")

    out = report.news_pipeline_probe(date(2026, 11, 20))
    assert out["missing"] == []
    assert out["tables"]["news_feed"]["gap"] is False


# ── 交易日判定：日历优先，不能拿「指数日K 分区」当主判据 ──────────────
#
# 2026-11-06 起连续 13 个工作日 rc=2 空跑（11-06/09~13/16~20/23），根因就是
# `main()` 用的 is_trading_day 只看指数日K 分区，而那个分区要盘后 19:00 才写，
# 日报 16:30 触发时必然不存在 → 每个工作日都被判「非交易日」直接退出。


def _seed_calendar(report, tmp_path, days):
    """在隔离 data_dir 里落一份交易日历。"""
    from app.services import trading_calendar as tc
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    tc.upsert(data_dir, days, source="axdata")
    tc.load(data_dir, force=True)


def test_is_trading_day_uses_calendar_not_index_partition(report, tmp_path, monkeypatch):
    """16:30 的真实状态：指数日K 分区还没写，但日历说是交易日 → 必须判 True。

    这条锁住 13 个工作日空跑事故。
    """
    _seed_calendar(report, tmp_path, [date(2026, 11, 23), date(2026, 11, 24)])
    monkeypatch.setattr(report, "DATA_DIR", tmp_path / "data")
    # 当日指数分区刻意不写 —— 复刻 16:30 盘后管道尚未跑的现场
    assert report.part_path("kline_index_daily", date(2026, 11, 24)) is None
    assert report.is_trading_day(date(2026, 11, 24)) is True


def test_is_trading_day_rejects_holiday_even_with_stale_partition(report, tmp_path, monkeypatch):
    """日历说休市，即便分区有残留（历史写坏过）也必须判 False。

    日历只存开市日，所以「某天休市」的判定要求该日落在日历覆盖区间内
    （lo <= day <= hi）却不在开市集合里 —— 这正是 09-30 / 11-23 两端的作用。
    """
    _seed_calendar(report, tmp_path, [date(2026, 9, 30), date(2026, 11, 23)])
    monkeypatch.setattr(report, "DATA_DIR", tmp_path / "data")
    _write_partition(tmp_path / "data", "kline_index_daily", "2026-10-01", nested=False)
    assert report.is_trading_day(date(2026, 10, 1)) is False


def test_is_trading_day_falls_back_when_calendar_out_of_range(report, tmp_path, monkeypatch):
    """日历覆盖不到的日子（表外）才退回分区判据 —— 不能假装知道。"""
    _seed_calendar(report, tmp_path, [date(2026, 11, 23)])
    monkeypatch.setattr(report, "DATA_DIR", tmp_path / "data")
    _write_partition(tmp_path / "data", "kline_index_daily", "2026-10-01", nested=False)
    # 10-01 早于日历最早日 → 日历无资格回答 → 退回分区判据 → 有分区即 True
    assert report.is_trading_day(date(2026, 10, 1)) is True


def test_is_trading_day_weekend_false(report, tmp_path, monkeypatch):
    _seed_calendar(report, tmp_path, [date(2026, 11, 23)])
    monkeypatch.setattr(report, "DATA_DIR", tmp_path / "data")
    assert report.is_trading_day(date(2026, 11, 22)) is False  # 周日


def test_etf_gap_counts_today_from_calendar(report, tmp_path, monkeypatch):
    """ETF 缺口基准必须是日历，不能是分区 —— 否则当日永远算不进缺口。

    事故形态：16:30 跑报告时 ETF 日K 当日分区不存在（正常），旧口径的 ref
    取自指数分区，当日不在 ref 里 → 报告显示「无缺口」，掩盖真实缺失。
    """
    _seed_calendar(report, tmp_path, [date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24)])
    monkeypatch.setattr(report, "DATA_DIR", tmp_path / "data")
    # ETF 日K 只到 11-23，缺 11-24
    for day in ("2026-11-20", "2026-11-23"):
        _write_partition(tmp_path / "data", "kline_etf_daily", day, nested=False)

    gap = report.etf_gap(date(2026, 11, 24))
    assert gap["latest"] == date(2026, 11, 23)
    assert gap["missing"] == [date(2026, 11, 24)]
