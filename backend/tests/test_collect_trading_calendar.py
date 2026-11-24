"""collect_trading_calendar.py 的采集源测试。全离线。

两条采集路径各锁一件事：
1. 主路径 AxData `trade_cal` —— 只收 is_open=1，且必须发显式 `limit: null`
   （省略该字段源端吃默认 1000 行，会静默截断成「只有前 1000 个交易日」）。
2. 备用路径深交所月历 `--year` —— 只收 jybz=1，某月失败不拖垮整年。
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))

import collect_trading_calendar as cal  # noqa: E402


class _JsonResp:
    """urllib.urlopen 的最小替身：支持 json.load(resp)。"""

    def __init__(self, payload):
        self._raw = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        return self._raw


def test_fetch_axdata_trade_cal_filters_is_open(monkeypatch):
    """只收 is_open=1 的日子；休市行（周末/节假日）必须被丢掉。"""
    payload = {"success": True, "data": [
        {"cal_date": "20261123", "is_open": 1},
        {"cal_date": "20261122", "is_open": 0},   # 周日
        {"cal_date": "20261124", "is_open": 1},
        {"cal_date": "20261001", "is_open": 0},   # 国庆
    ], "meta": {"count": 4}}
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: _JsonResp(payload))
    got = cal.fetch_axdata_trade_cal()
    assert got == [date(2026, 11, 23), date(2026, 11, 24)]


def test_fetch_axdata_trade_cal_sends_explicit_null_limit(monkeypatch):
    """必须发 `"limit": null` 而不是省略 —— 源端默认 1000 会静默截断。

    2026-11-10 实测过同类坑：省略 limit 只回 1000 行，表面成功、大段静默丢数据。
    """
    captured: dict = {}

    def fake_urlopen(req, timeout=30):
        captured.update(json.loads(req.data.decode()))
        return _JsonResp({"success": True, "data": [], "meta": {"count": 0}})

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    cal.fetch_axdata_trade_cal()
    assert "limit" in captured, "limit 字段必须显式出现"
    assert captured["limit"] is None, "limit 必须是 null（不设上限）"
    assert captured["table"] == "trade_cal"


def test_fetch_axdata_trade_cal_returns_empty_on_failure(monkeypatch):
    """源端不可达时返回空列表（由调用方报错退出），不抛异常。"""
    import urllib.error
    import urllib.request

    def boom(req, timeout=30):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert cal.fetch_axdata_trade_cal() == []


def test_fetch_axdata_trade_cal_tolerates_bad_rows(monkeypatch):
    """脏行（日期格式错、is_open 缺失）跳过，不影响其余行。"""
    payload = {"success": True, "data": [
        {"cal_date": "20261124", "is_open": 1},
        {"cal_date": "not-a-date", "is_open": 1},
        {"cal_date": "20261123"},              # is_open 缺失 → 视为休市
        {"cal_date": "20261125", "is_open": 1},
    ], "meta": {"count": 4}}
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=30: _JsonResp(payload))
    assert cal.fetch_axdata_trade_cal() == [date(2026, 11, 24), date(2026, 11, 25)]


def test_fetch_year_szse_filters_by_jybz(monkeypatch):
    """只收 jybz=='1' 的日子, 周末 jybz=='0' 必须被丢掉。"""
    payloads = {
        1: {"data": [
            {"jyrq": "2026-01-02", "jybz": "1"},
            {"jyrq": "2026-01-03", "jybz": "0"},
            {"jyrq": "2026-01-04", "jybz": "0"},
            {"jyrq": "2026-01-05", "jybz": "1"},
        ]},
    }


    class _Resp:
        def __init__(self, data):
            self._data = data
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self, *a):
            import json
            return json.dumps(self._data).encode()
        def close(self):
            pass

    import json, urllib.request

    def fake_urlopen(req, timeout=20):
        # URL 里带 month=YYYY-MM
        m = int(str(req.full_url).rsplit("-", 1)[-1])
        return _Resp(payloads.get(m, {"data": []}))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    got = cal.fetch_year_szse(2026)
    assert got == [date(2026, 1, 2), date(2026, 1, 5)]


def test_fetch_year_szse_empty_when_not_published(monkeypatch):
    """次年安排未公布时深交所返回空 —— 不能当成错误。"""
    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return b'{"data": []}'

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=20: _Resp())
    assert cal.fetch_year_szse(2027) == []


def test_fetch_year_szse_skips_bad_month(monkeypatch):
    """某月请求失败不拖垮整年, 其余月份照常收。"""
    import json, urllib.request

    class _Resp:
        def __init__(self, data): self._data = data
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, *a): return json.dumps(self._data).encode()

    def fake_urlopen(req, timeout=20):
        m = int(str(req.full_url).rsplit("-", 1)[-1])
        if m == 3:
            raise TimeoutError("boom")
        return _Resp({"data": [{"jyrq": f"2026-{m:02d}-01", "jybz": "1"}]})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    got = cal.fetch_year_szse(2026)
    assert len(got) == 11
    assert date(2026, 3, 1) not in got
