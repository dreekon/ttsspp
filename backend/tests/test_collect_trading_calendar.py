"""collect_trading_calendar.py 的 --year 模式（深交所月历）测试。全离线。"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))

import collect_trading_calendar as cal  # noqa: E402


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
