"""AxData `moneyflow` → 资金流面板契约测试（纯逻辑，无网络）。"""
from __future__ import annotations

from app.services import axdata_moneyflow as mf


class _FakeClient:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.closed = False
        self.calls: list[dict] = []

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append({"table": table, "filters": filters})
        wanted = (filters or {}).get("symbol")
        wanted_id = (filters or {}).get("instrument_id")
        rows = self._rows
        if wanted is not None:
            rows = [r for r in rows if r.get("symbol") == wanted]
        elif wanted_id is not None:
            rows = [r for r in rows if r.get("instrument_id") == wanted_id]
        yield rows

    def close(self) -> None:
        self.closed = True


def _row(**overrides) -> dict:
    base = {
        "instrument_id": "600519.SH",
        "symbol": "600519",
        "trade_date": "20261110",
        "main_net": 1.0e8,
        "jumbo_net": 6.0e7,
        "big_net": 4.0e7,
        "mid_net": -8.0e7,
        "small_net": -2.0e7,
        "main_net_pct": 3.2,
        "jumbo_net_pct": 1.9,
        "big_net_pct": 1.3,
        "mid_net_pct": -2.5,
        "small_net_pct": -0.7,
        "close": 1500.0,
        "change_pct": 1.2,
        "source": "eastmoney",
    }
    base.update(overrides)
    return base


def test_load_daily_maps_dates_and_keeps_newest_rows():
    rows = [_row(trade_date=f"2026110{i}", main_net=float(i)) for i in range(1, 4)]
    client = _FakeClient(rows)

    out = mf.load_daily("600519.SH", days=2, client=client)

    assert [row["date"] for row in out] == ["2026-11-02", "2026-11-03"]
    assert [row["main_net"] for row in out] == [2.0, 3.0]
    assert client.calls[0]["filters"] == {"symbol": "600519"}
    assert client.closed is False


def test_load_daily_falls_back_to_instrument_id_when_symbol_empty():
    """历史行的 `symbol` 可能为空，必须再按带后缀的 instrument_id 试一次。"""
    client = _FakeClient([_row(symbol=None)])

    out = mf.load_daily("600519.SH", days=5, client=client)

    assert len(out) == 1
    assert out[0]["main_net"] == 1.0e8
    assert client.calls[-1]["filters"] == {"instrument_id": "600519.SH"}


def test_load_daily_sorts_ascending_and_skips_bad_dates():
    client = _FakeClient([
        _row(trade_date="20261110", main_net=3.0),
        _row(trade_date="bad", main_net=99.0),
        _row(trade_date="20261107", main_net=1.0),
    ])

    out = mf.load_daily("600519.SH", days=10, client=client)

    assert [row["date"] for row in out] == ["2026-11-07", "2026-11-10"]


def test_load_daily_returns_old_bridge_shape():
    client = _FakeClient([_row()])

    out = mf.load_daily("600519.SH", client=client)

    assert out[0]["date"] == "2026-11-10"
    assert out[0]["main_net"] == 1.0e8
    assert out[0]["source"] == "eastmoney"
