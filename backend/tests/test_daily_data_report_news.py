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
