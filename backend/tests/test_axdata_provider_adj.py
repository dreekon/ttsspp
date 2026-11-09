"""AxData adj_factor 契约测试 (离线, 假 client + 本地收盘帧)。

红线 (每条都对应一次实测校准, 错了不会抛异常, 只会安静地把复权价算错):
- **单位**: fuyao dump 已是**每股**口径, 不能像 TDX 那样 ÷10;
- **口径**: `ex_factor = prev_close / ref`, `ref` 必须 half-up 保留 2 位后再算比值;
- **前收盘来源**: 必须用本地 `kline_daily` 原始收盘, 不能用 AxData `daily`
  (实测停牌期空洞 + 代码复用错配);
- **配股**: 配股但配股价缺失的事件必须跳过, 不能拿 1.0 假装无事件;
- **自检**: 复权后涨跌幅超出板限 + 2% 的事件必须剔除 (fuyao 同口径)。
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.data_providers.base import ProviderRequestError
from app.plugins.axdata import mapping
from app.plugins.axdata.provider import AxDataProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"


def _rows(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


class FakeAdjClient:
    """假 client: 只实现 adj_factor 用到的那两条接口。"""

    def __init__(
        self,
        *,
        rows: list[dict] | None = None,
        error: Exception | None = None,
        tdx_rows: list[dict] | None = None,
    ) -> None:
        self.rows = rows if rows is not None else _rows("request_adj_fuyao.json")
        self.error = error
        self.tdx_rows = tdx_rows or []
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def request_interface(self, name, *, params, fields=None):
        self.calls.append((name, dict(params)))
        # 只让主源失败: 回退通道必须能正常返回, 否则测不出「回退成功」
        if self.error is not None and name == "stock_adj_factor_fuyao":
            raise self.error
        if name == "stock_adj_factor_fuyao":
            return self.rows
        return self.tdx_rows

    def close(self) -> None:
        self.closed = True


def _closes(rows: list[tuple[str, str, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {
            "symbol": [r[0] for r in rows],
            "date": [date.fromisoformat(r[1]) for r in rows],
            "close": [r[2] for r in rows],
        }
    )


# ---------------------------------------------------------------- 单位口径
def test_fuyao_events_are_per_share_not_per_ten() -> None:
    """同花顺 dump 的 30.876 是**每股**派息 (TDX 的 c1 才是每 10 股)。"""
    rows = _rows("request_adj_fuyao.json")
    frame = mapping.adj_events_from_fuyao_rows(rows)
    first = frame.filter(pl.col("trade_date") == date(2024, 6, 19)).to_dicts()[0]
    assert first["dividend"] == pytest.approx(30.876)  # 不是 3.0876
    assert first["bonus"] == 0.0
    assert first["allot"] == 0.0


def test_tdx_events_are_divided_by_ten() -> None:
    """TDX 回退通道的 c1/c3/c4 是每 10 股口径, 必须 ÷10。"""
    frame = mapping.adj_events_from_rows(
        [{
            "instrument_id": "601012.SH",
            "event_date": "2012-06-26",
            "c1": 1.5, "c2": 0.0, "c3": 8.0, "c4": 0.0,
        }]
    )
    row = frame.to_dicts()[0]
    assert row["dividend"] == pytest.approx(0.15)
    assert row["bonus"] == pytest.approx(0.8)


def test_same_day_split_rows_are_merged() -> None:
    """同日拆行 (分红 + 送转) 合并成一条, 配股价取 max。"""
    frame = mapping.adj_events_from_fuyao_rows([
        {"instrument_id": "600000.SH", "ex_date": "20240619",
         "dividend_per_share": 0.2, "per_share_bonus": 0.0,
         "allotment_ratio": 0.0, "allotment_price": 0.0},
        {"instrument_id": "600000.SH", "ex_date": "20240619",
         "dividend_per_share": 0.0, "per_share_bonus": 0.3,
         "allotment_ratio": 0.1, "allotment_price": 5.0},
    ])
    assert frame.height == 1
    row = frame.to_dicts()[0]
    assert row["dividend"] == pytest.approx(0.2)
    assert row["bonus"] == pytest.approx(0.3)
    assert row["allot"] == pytest.approx(0.1)
    assert row["allot_price"] == pytest.approx(5.0)


def test_all_zero_component_events_are_dropped() -> None:
    """无分红送配的事件没有可推导的因子, 必须丢弃 (不能留下「因子=1」的假事件)。"""
    frame = mapping.adj_events_from_fuyao_rows([
        {"instrument_id": "600000.SH", "ex_date": "20240619",
         "dividend_per_share": 0.0, "per_share_bonus": 0.0,
         "allotment_ratio": 0.0, "allotment_price": 0.0},
    ])
    assert frame.is_empty()


# ---------------------------------------------------------------- 因子公式
def test_ref_price_is_half_up_two_decimals() -> None:
    """交易所参考价 half-up 保留 2 位, 与 `fuyao.provider._ref_price` 逐字同式。

    注意 half-up 作用在**浮点值**上: 9.665 的二进制表示略小于 9.665,
    `floor(9.665*100+0.5)` = 966 → 9.66。这与 fuyao 现有实现完全一致, 不是 bug;
    要守住的是「不能用 `round`」(2.675 处 round 给 2.67, half-up 给 2.68)。
    """
    assert mapping.ref_price(10.0, 0.333, 0.0, 0.0, 0.0) == pytest.approx(9.67)
    # 2.675 是 half-up 与银行家舍入分歧的经典点: round → 2.67, half-up → 2.68
    assert round(2.675, 2) == 2.67
    assert mapping.ref_price(2.675, 0.0, 0.0, 0.0, 0.0) == pytest.approx(2.68)


def test_factor_is_prev_close_over_rounded_ref() -> None:
    """`ex_factor = prev_close / ref`; 参考价先舍入再算比值, 顺序不可反。"""
    prev = 13.43
    ref = mapping.ref_price(prev, 0.13, 0.0, 0.0, 0.0)
    assert ref == pytest.approx(13.30)
    frame = mapping.adj_factor_from_events(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "trade_date": [date(2019, 6, 26)],
            "dividend": [0.13], "bonus": [0.0], "allot": [0.0], "allot_price": [0.0],
        }),
        {"000001.SZ": {date(2019, 6, 25): prev}},
    )
    assert frame["ex_factor"][0] == prev / ref


def test_allot_without_price_is_skipped() -> None:
    """配股但配股价缺失 → 无法推导参考价, 跳过而不是按 1.0 假装无事件。"""
    frame = mapping.adj_factor_from_events(
        pl.DataFrame({
            "symbol": ["600000.SH"], "trade_date": [date(2024, 6, 19)],
            "dividend": [0.0], "bonus": [0.0], "allot": [0.1], "allot_price": [0.0],
        }),
        {"600000.SH": {date(2024, 6, 18): 10.0}},
    )
    assert frame.is_empty()


def test_price_limit_self_check_rejects_bad_event() -> None:
    """复权后涨跌幅超出板限 + 2% 的事件必须剔除 (宁缺勿错)。"""
    frame = mapping.adj_factor_from_events(
        pl.DataFrame({
            "symbol": ["600000.SH"], "trade_date": [date(2024, 6, 19)],
            "dividend": [0.0], "bonus": [1.0], "allot": [0.0], "allot_price": [0.0],
        }),
        {"600000.SH": {date(2024, 6, 18): 10.0, date(2024, 6, 19): 10.05}},
    )
    assert frame.is_empty()


def test_self_check_accepts_plausible_event() -> None:
    """正常的 10 派 3 元事件必须留下 (自检不能把好事件也拦掉)。"""
    frame = mapping.adj_factor_from_events(
        pl.DataFrame({
            "symbol": ["600000.SH"], "trade_date": [date(2024, 6, 19)],
            "dividend": [0.3], "bonus": [0.0], "allot": [0.0], "allot_price": [0.0],
        }),
        {"600000.SH": {date(2024, 6, 18): 10.0, date(2024, 6, 19): 9.71}},
    )
    assert frame.height == 1


# ---------------------------------------------------------------- 向量化路径
def test_frame_path_matches_dict_path_bit_for_bit() -> None:
    """`adj_factor_from_frame` (join 定位) 与逐事件版本必须逐位一致。

    1 ULP 的差异会让下游 `_merge_adj_factor_store` 误判「因子变了」并触发
    全市场 enriched 重算, 所以这里断言的是 `==` 而不是 `approx`。
    """
    events = pl.DataFrame({
        "symbol": ["000001.SZ"] * 3,
        "trade_date": [date(2019, 6, 26), date(2020, 5, 28), date(2024, 6, 19)],
        "dividend": [0.13, 0.17, 0.246],
        "bonus": [0.0, 0.0, 0.0],
        "allot": [0.0, 0.0, 0.0],
        "allot_price": [0.0, 0.0, 0.0],
    })
    closes = _closes([
        ("000001.SZ", "2019-06-25", 13.43),
        ("000001.SZ", "2019-06-26", 13.05),
        ("000001.SZ", "2020-05-27", 13.00),
        ("000001.SZ", "2020-05-28", 12.83),
        ("000001.SZ", "2024-06-18", 10.50),
        ("000001.SZ", "2024-06-19", 10.32),
    ])
    dict_path = mapping.adj_factor_from_events(
        events,
        {"000001.SZ": dict(zip(closes["date"].to_list(), closes["close"].to_list(), strict=True))},
    )
    frame_path = mapping.adj_factor_from_frame(events, closes)
    assert frame_path.height == dict_path.height == 3
    assert frame_path["ex_factor"].to_list() == dict_path["ex_factor"].to_list()
    assert frame_path["prev_close"].to_list() == dict_path["prev_close"].to_list()


def test_frame_path_uses_strictly_earlier_close() -> None:
    """前收盘必须是**严格早于**除权日的那根 (除权日当天收盘不能当前收盘)。"""
    events = pl.DataFrame({
        "symbol": ["600000.SH"], "trade_date": [date(2024, 6, 19)],
        "dividend": [0.3], "bonus": [0.0], "allot": [0.0], "allot_price": [0.0],
    })
    closes = _closes([
        ("600000.SH", "2024-06-18", 10.0),
        ("600000.SH", "2024-06-19", 9.71),
    ])
    frame = mapping.adj_factor_from_frame(events, closes)
    assert frame["prev_close"][0] == 10.0


# ---------------------------------------------------------------- provider 接线
def test_provider_requests_fuyao_events_with_code_filter() -> None:
    client = FakeAdjClient()
    provider = AxDataProvider(client=client)
    provider._read_local_closes = lambda symbols: _closes([  # type: ignore[method-assign]
        ("600519.SH", "2024-06-18", 1500.0),
        ("600519.SH", "2024-06-19", 1470.0),
    ])
    frame = provider.get_adj_factors(["600519.SH"], None, None)
    provider.close()
    assert client.calls[0][0] == "stock_adj_factor_fuyao"
    assert client.calls[0][1]["code"] == ["600519.SH"]
    assert client.calls[0][1]["include_future"] is False
    assert frame.height >= 1


def test_provider_falls_back_to_tdx_and_warns(caplog) -> None:
    """主源不可用 → 回退 TDX 并 WARNING (该表漏配股, 必须可追溯)。"""
    client = FakeAdjClient(
        error=ProviderRequestError("AxData 临时请求 stock_adj_factor_fuyao 不存在"),
        tdx_rows=[{
            "instrument_id": "600519.SH", "event_date": "2024-06-19",
            "c1": 308.76, "c2": 0.0, "c3": 0.0, "c4": 0.0,
        }],
    )
    provider = AxDataProvider(client=client)
    provider._read_local_closes = lambda symbols: _closes([  # type: ignore[method-assign]
        ("600519.SH", "2024-06-18", 1500.0),
        ("600519.SH", "2024-06-19", 1470.0),
    ])
    with caplog.at_level("WARNING"):
        frame = provider.get_adj_factors(["600519.SH"], None, None)
    provider.close()
    assert [c[0] for c in client.calls] == [
        "stock_adj_factor_fuyao", "stock_capital_changes_tdx",
    ]
    assert frame.height == 1
    assert "漏配股" in caplog.text


def test_provider_returns_empty_for_etf() -> None:
    """事件源不含基金 → 空手而归, 由上层回退原源 (与 fuyao 对 ETF 行为一致)。"""
    client = FakeAdjClient()
    provider = AxDataProvider(client=client)
    frame = provider.get_adj_factors(["510050.SH"], None, None, asset_type="etf")
    provider.close()
    assert frame.is_empty()
    assert client.calls == []


def test_provider_returns_empty_when_local_closes_missing() -> None:
    """本地无 K 线 → 无法配前收盘, 如实返回空 (不伪造因子)。"""
    provider = AxDataProvider(client=FakeAdjClient())
    provider._read_local_closes = lambda symbols: pl.DataFrame(  # type: ignore[method-assign]
        schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64}
    )
    frame = provider.get_adj_factors(["600519.SH"], None, None)
    provider.close()
    assert frame.is_empty()
    assert frame.columns == list(mapping.empty_adj_factor().columns)
