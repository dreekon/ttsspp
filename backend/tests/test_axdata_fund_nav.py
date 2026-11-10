"""AxData `fund_nav` → S10 净值契约测试（纯逻辑，无网络）。

钉住三件会静默出错的事：
1. 日期必须归一成 `YYYY-MM-DD`，否则 `_pick_nav()` 会判每只都「已过期」；
2. `nav` 为空/非正的行不能覆盖上一交易日的有效净值；
3. `acc_nav` 口径不同（AxData 是元，TSP 旧表是涨幅%），必须置空而不是透传。
"""
from __future__ import annotations

from app.services import axdata_fund_nav as nav


class _FakeClient:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.closed = False
        self.calls: list[dict] = []

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append({"table": table, "fields": list(fields), "filters": filters})
        rows = self._rows
        if filters and filters.get("code"):
            wanted = set(filters["code"])
            rows = [row for row in rows if row.get("code") in wanted]
        yield rows

    def close(self) -> None:
        self.closed = True


def _row(**overrides) -> dict:
    base = {"code": "159915", "date": "20261110", "nav": 2.5112, "acc_nav": 2.9, "source": "eastmoney"}
    base.update(overrides)
    return base


def test_rows_to_latest_normalizes_date_to_iso():
    out = nav.rows_to_latest([_row()])
    assert out["159915"]["date"] == "2026-11-10"


def test_rows_to_latest_accepts_already_iso_date():
    out = nav.rows_to_latest([_row(date="2026-11-10")])
    assert out["159915"]["date"] == "2026-11-10"


def test_rows_to_latest_keeps_newest_per_code():
    out = nav.rows_to_latest([
        _row(date="20261109", nav=2.48),
        _row(date="20261110", nav=2.51),
        _row(code="501225", date="20261109", nav=2.4801),
    ])
    assert out["159915"]["nav"] == 2.51
    assert out["501225"]["date"] == "2026-11-09"


def test_rows_to_latest_ignores_rows_without_nav():
    """源端停牌/未公布时会给 null nav；不能让它顶掉上一交易日的有效值。"""
    out = nav.rows_to_latest([
        _row(date="20261109", nav=2.48),
        _row(date="20261110", nav=None),
    ])
    assert out["159915"]["date"] == "2026-11-09"
    assert out["159915"]["nav"] == 2.48


def test_rows_to_latest_drops_non_positive_nav():
    out = nav.rows_to_latest([_row(nav=0), _row(code="501225", nav=-1)])
    assert out == {}


def test_rows_to_latest_does_not_pass_through_acc_nav():
    """AxData acc_nav 是累计净值(元)，TSP 旧表是涨幅(%) — 同名不同义，必须置空。"""
    out = nav.rows_to_latest([_row(acc_nav=4.3852)])
    assert out["159915"]["acc_nav"] is None
    assert out["159915"]["src"] == "axdata:eastmoney"


def test_load_latest_filters_by_codes_and_does_not_close_external_client():
    client = _FakeClient([_row(), _row(code="501225", date="20261109", nav=2.4801)])

    out = nav.load_latest(["159915"], client=client)

    assert set(out) == {"159915"}
    assert client.calls[0]["table"] == "fund_nav"
    assert client.calls[0]["filters"] == {"code": ["159915"]}
    assert client.closed is False, "外部传入的 client 不应被关闭"


def test_load_latest_without_codes_does_not_send_filters():
    client = _FakeClient([_row()])

    nav.load_latest(client=client)

    assert client.calls[0]["filters"] is None
