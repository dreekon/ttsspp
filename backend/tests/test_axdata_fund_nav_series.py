"""AxData `fund_nav` 历史序列契约测试（纯逻辑，无网络）。"""
from __future__ import annotations

import pytest

from app.services import axdata_fund_nav as nav


class _FakeClient:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.calls: list[dict] = []

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append({"filters": filters, "start": start_date, "end": end_date})
        yield self._rows

    def close(self) -> None:
        pass


def _row(day: str, value: float) -> dict:
    return {"code": "159915", "date": day, "nav": value, "acc_nav": 9.9, "source": "eastmoney"}


def test_load_series_sorts_ascending_and_normalizes_dates():
    client = _FakeClient([_row("20261110", 2.51), _row("20261107", 2.48)])

    out = nav.load_series("159915", client=client)

    assert [row["date"] for row in out] == ["2026-11-07", "2026-11-10"]
    assert client.calls[0]["filters"] == {"code": "159915"}


def test_load_series_passes_window_in_vendor_format():
    client = _FakeClient([])

    nav.load_series("159915", start_date="2026-01-01", end_date="20261110", client=client)

    assert client.calls[0]["start"] == "20260101"
    assert client.calls[0]["end"] == "20261110"


def test_load_series_rejects_bad_date():
    with pytest.raises(ValueError):
        nav.load_series("159915", start_date="2026/01/01", client=_FakeClient([]))


def test_load_series_drops_empty_and_non_positive_nav():
    client = _FakeClient([
        _row("20261107", 2.48),
        _row("20261110", 0),
        {"code": "159915", "date": "20261111", "nav": None, "source": "eastmoney"},
    ])

    out = nav.load_series("159915", client=client)

    assert [row["date"] for row in out] == ["2026-11-07"]


def test_load_series_does_not_pass_through_acc_nav():
    out = nav.load_series("159915", client=_FakeClient([_row("20261110", 2.51)]))
    assert out[0]["acc_nav"] is None
    assert out[0]["src"] == "axdata:eastmoney"
