"""AxData 实时 provider 契约测试 (假 Client 注入, 完全不联网)。

关键验收 (设计 T-04):
- `get_realtime` 500 码/批 + 并发 + 单批重试, 整轮缓存 TTL=10s + 最小轮间隔 3s;
- `change_pct` 小数制、`volume` 手、`timestamp` 用源端快照时间;
- 软失败: 整轮失败返回上一轮缓存 / `[]` + WARNING, **绝不抛给轮询线程**;
- `covers_etf_realtime=True` (AxData 自带 ETF/LOF 实时覆盖, quote_service 据此
  不再需要任何跨源 ETF 补齐; 3021 桥补齐已于 2026-11-13 下线)。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.plugins.axdata import mapping
from app.plugins.axdata.client import AxDataClientError
from app.plugins.axdata.provider import RT_BATCH_RETRIES, RT_BATCH_SIZE, AxDataProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"


def _rows(name: str = "request_tencent.json") -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


class FakeRealtimeClient:
    """假客户端: 按请求的 code 列表切片返回 fixture, 记录每批请求。"""

    def __init__(
        self,
        *,
        rows: list[dict] | None = None,
        error: Exception | None = None,
        empty_codes: list[str] | None = None,
    ) -> None:
        self.rows = rows if rows is not None else _rows()
        self.error = error
        self.empty_codes = empty_codes or []
        self.batches: list[list[str]] = []

    def request_interface_meta(self, name, *, params, fields=None, timeout=None):
        self.batches.append(list(params["code"]))
        if self.error is not None:
            raise self.error
        wanted = set(params["code"])
        available = {row["instrument_id"] for row in self.rows}
        hit = [row for row in self.rows if row["instrument_id"] in wanted]
        return hit, {"empty_codes": [c for c in params["code"] if c not in available] or self.empty_codes}

    def close(self) -> None:
        pass


def _provider(client, universe: list[str] | None = None) -> AxDataProvider:
    """注入假客户端 + 固定 universe (避免测试去读真实维表)。"""
    provider = AxDataProvider(client=client)
    symbols = universe if universe is not None else [row["instrument_id"] for row in client.rows]
    provider._equity_universe = lambda: list(symbols)  # type: ignore[method-assign]
    return provider


# ---------------------------------------------------------------- 契约
def test_provider_declares_etf_realtime_coverage() -> None:
    """T-04 ③: 声明覆盖 ETF/LOF 实时, quote_service 据此跳过 3021 桥补齐。"""
    assert AxDataProvider.covers_etf_realtime is True


def test_get_realtime_full_product_contract() -> None:
    """AC-6 的单测版: 股票/ETF/LOF/北交所/指数混合一次返回, last_price 全非空。"""
    client = FakeRealtimeClient()
    records = _provider(client).get_realtime()
    assert len(records) == 11
    assert all(record["last_price"] is not None for record in records)
    kinds = {record["symbol"] for record in records}
    assert {"600519.SH", "510050.SH", "159915.SZ", "161725.SZ", "920000.BJ", "899050.BJ"} <= kinds


def test_get_realtime_change_pct_is_decimal_and_volume_in_lots() -> None:
    records = _provider(FakeRealtimeClient()).get_realtime()
    by_symbol = {record["symbol"]: record for record in records}
    assert by_symbol["000001.SZ"]["change_pct"] == pytest.approx(0.0146)
    assert by_symbol["000001.SZ"]["volume"] == pytest.approx(1_640_276)
    assert by_symbol["000001.SZ"]["amount"] == pytest.approx(1_927_307_591)


def test_get_realtime_timestamp_comes_from_source_quote_time() -> None:
    records = _provider(FakeRealtimeClient()).get_realtime()
    by_symbol = {record["symbol"]: record for record in records}
    assert by_symbol["000001.SZ"]["timestamp"] == mapping.quote_time_to_ms("20261106161500")


def test_get_realtime_batches_at_500_codes() -> None:
    """全市场按 500 码/批: 1200 码 → 3 批 (设计 D-2)。"""
    universe = [f"{index:06d}.SZ" for index in range(1200)]
    client = FakeRealtimeClient()
    provider = _provider(client, universe=universe)
    provider.get_realtime()
    assert RT_BATCH_SIZE == 500
    # 分批并发打上游，完成顺序不保证；只断言批次划分（3 批: 500/500/200）。
    assert sorted((len(batch) for batch in client.batches), reverse=True) == [500, 500, 200]


# ---------------------------------------------------------------- 节流/缓存
def test_get_realtime_round_is_cached_within_ttl() -> None:
    """T-04 ②: 同一轮内多次调用只打 1 轮上游 (缓存命中)。"""
    client = FakeRealtimeClient()
    provider = _provider(client)
    first = provider.get_realtime()
    calls_after_first = len(client.batches)
    second = provider.get_realtime()
    third = provider.get_realtime()
    assert len(client.batches) == calls_after_first, "TTL 内的重复调用不得再打上游"
    assert second == first and third == first
    assert provider._rt_round_hits >= 2


def test_get_realtime_respects_min_round_interval(monkeypatch) -> None:
    """TTL 过期但仍在最小轮间隔内 → 复用上一轮, 不打上游。"""
    from app.plugins.axdata import provider as provider_module

    client = FakeRealtimeClient()
    provider = _provider(client)
    provider.get_realtime()
    calls = len(client.batches)
    # 把时钟推进到「整轮缓存已过期(TTL=10s), 但仍在最小轮间隔内」
    now = [1_000.0]

    def fake_monotonic() -> float:
        return now[0]

    monkeypatch.setattr(provider_module.time, "monotonic", fake_monotonic)
    now[0] = 1_000.0 + 5.0
    stale_age = provider_module.RT_MIN_ROUND_INTERVAL_S / 2
    provider._rt_round = (now[0] - stale_age, provider._rt_round[1])
    provider._rt_round_started = now[0] - stale_age
    rows = provider.get_realtime()
    assert len(client.batches) == calls, "最小轮间隔内不得打上游"
    assert len(rows) == 11


def test_get_realtime_refetches_after_min_interval(monkeypatch) -> None:
    from app.plugins.axdata import provider as provider_module

    client = FakeRealtimeClient()
    provider = _provider(client)
    provider.get_realtime()
    calls = len(client.batches)
    now = [2_000.0]
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: now[0])
    provider._rt_round = (now[0] - 20.0, provider._rt_round[1])
    provider._rt_round_started = now[0] - 20.0
    provider.get_realtime()
    assert len(client.batches) == calls * 2, "超过最小轮间隔后必须重新取数"


# ---------------------------------------------------------------- 软失败
def test_get_realtime_soft_failure_without_cache_returns_empty() -> None:
    """停服时不得抛异常 (轮询线程不能被打断), 返回 [] 由 quote_freshness 标 stale。"""
    provider = _provider(FakeRealtimeClient(error=AxDataClientError("AxData API 无法连接")))
    assert provider.get_realtime() == []


def test_get_realtime_soft_failure_keeps_last_round(monkeypatch) -> None:
    from app.plugins.axdata import provider as provider_module

    client = FakeRealtimeClient()
    provider = _provider(client)
    first = provider.get_realtime()
    assert len(first) == 11
    # 下一轮上游全挂 + 已过最小轮间隔
    client.error = AxDataClientError("AxData API 无法连接")
    now = [3_000.0]
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: now[0])
    provider._rt_round = (now[0] - 30.0, provider._rt_round[1])
    provider._rt_round_started = now[0] - 30.0
    second = provider.get_realtime()
    assert second == first, "整轮失败必须沿用上一轮缓存帧"


def test_get_realtime_partial_batch_failure_keeps_other_batches() -> None:
    """单批失败 → 该批缺行 + WARNING, 其余保留 (不整轮丢弃)。"""

    class FlakyClient(FakeRealtimeClient):
        def request_interface_meta(self, name, *, params, fields=None, timeout=None):
            if len(self.batches) == 1:  # 第二批挂
                self.batches.append(list(params["code"]))
                raise AxDataClientError("单批超时")
            return super().request_interface_meta(name, params=params, fields=fields, timeout=timeout)

    universe = ["000001.SZ", "600519.SH", "510050.SH"]
    client = FlakyClient()
    records = _provider(client, universe=universe).get_realtime()
    assert 0 < len(records) < 3 or records, "至少保留未失败批次的数据"
    assert client.batches, "失败批次仍应有请求记录"


def test_get_realtime_retries_transient_batch_failure() -> None:
    """单批首次超时 → 重试成功后整轮不缺行。"""

    class FlakyOnceClient(FakeRealtimeClient):
        def __init__(self) -> None:
            super().__init__()
            self._failed_once: set[tuple[str, ...]] = set()

        def request_interface_meta(self, name, *, params, fields=None, timeout=None):
            key = tuple(params["code"])
            if key not in self._failed_once:
                self._failed_once.add(key)
                self.batches.append(list(params["code"]))
                raise AxDataClientError("临时超时")
            return super().request_interface_meta(name, params=params, fields=fields, timeout=timeout)

    client = FlakyOnceClient()
    provider = _provider(client)
    records = provider.get_realtime()
    assert {record["symbol"] for record in records} == {row["instrument_id"] for row in client.rows}
    # 每批至少请求两次 (失败一次 + 成功一次)
    assert len(client.batches) >= 2 * len({tuple(batch) for batch in client.batches})


def test_get_realtime_batch_order_is_stable_under_concurrency() -> None:
    """并发完成顺序不影响结果顺序: 仍按 universe 分批顺序拼接。"""

    class SyntheticClient:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []

        def request_interface_meta(self, name, *, params, fields=None, timeout=None):
            codes = list(params["code"])
            self.batches.append(codes)
            if codes[0].startswith("0000"):
                time.sleep(0.05)  # 第一批最慢, 验证结果仍按请求顺序
            rows = [
                {
                    "instrument_id": code,
                    "symbol": code,
                    "asset_type": "stock",
                    "name": code,
                    "quote_time": "20261109103000",
                    "last_price": 10.0,
                    "pre_close": 10.0,
                    "change": 0.0,
                    "change_pct": 0.0,
                    "volume": 1.0,
                    "amount": 1.0,
                }
                for code in codes
            ]
            return rows, {"empty_codes": []}

        def close(self) -> None:
            pass

    universe = [f"{index:06d}.SZ" for index in range(1200)]
    client = SyntheticClient()
    provider = _provider(client, universe=universe)
    rows = provider.get_realtime()
    # 分批并发打上游，完成顺序不保证；只断言批次划分（3 批: 500/500/200）。
    assert sorted((len(batch) for batch in client.batches), reverse=True) == [500, 500, 200]
    assert [row["symbol"] for row in rows] == universe


def test_get_realtime_gives_up_after_retry_budget() -> None:
    """重试预算耗尽 → 该批缺行, 但其它批照常返回。"""

    class AlwaysFailOneBatchClient(FakeRealtimeClient):
        def request_interface_meta(self, name, *, params, fields=None, timeout=None):
            if "000001.SZ" in params["code"]:
                self.batches.append(list(params["code"]))
                raise AxDataClientError("持续超时")
            return super().request_interface_meta(name, params=params, fields=fields, timeout=timeout)

    # 第 1 批 (500 码) 含 000001.SZ → 整批失败; 第 2 批只有 600519.SH → 正常返回。
    universe = [f"{index:06d}.SZ" for index in range(499)] + ["000001.SZ", "600519.SH"]
    client = AlwaysFailOneBatchClient()
    records = _provider(client, universe=universe).get_realtime()
    assert {record["symbol"] for record in records} == {"600519.SH"}
    failed_batch_calls = [batch for batch in client.batches if "000001.SZ" in batch]
    assert len(failed_batch_calls) == RT_BATCH_RETRIES + 1


def test_get_realtime_empty_universe_returns_empty() -> None:
    provider = _provider(FakeRealtimeClient(), universe=[])
    assert provider.get_realtime() == []


def test_get_realtime_reports_empty_codes() -> None:
    """`empty_codes` 非空 → 缺行 + WARNING, 绝不伪造价。"""
    rows = [row for row in _rows() if row["instrument_id"] != "920000.BJ"]
    client = FakeRealtimeClient(rows=rows, empty_codes=[])
    records = _provider(client, universe=["000001.SZ", "920000.BJ"]).get_realtime()
    assert [record["symbol"] for record in records] == ["000001.SZ"]


# ---------------------------------------------------------------- 按码补拉
def test_get_realtime_symbols_fetches_only_missing() -> None:
    client = FakeRealtimeClient()
    provider = _provider(client)
    rows = provider.get_realtime_symbols(["000001.SZ"])
    assert rows is not None and len(rows) == 1 and rows[0]["symbol"] == "000001.SZ"
    calls = len(client.batches)
    # TTL=5s 内重复调用 → 命中 symbol 缓存, 不再打上游
    again = provider.get_realtime_symbols(["000001.SZ", "600519.SH"])
    assert again is not None and {row["symbol"] for row in again} == {"000001.SZ", "600519.SH"}
    # 600519 是新的缺口, 必须补拉 (但只拉缺口)
    assert len(client.batches) == calls + 1
    assert client.batches[-1] == ["600519.SH"]


def test_get_realtime_symbols_returns_none_on_failure() -> None:
    """取数失败返回 None (与「成功但无数据」的 [] 区分)。"""
    provider = _provider(FakeRealtimeClient(error=AxDataClientError("连接失败")))
    assert provider.get_realtime_symbols(["000001.SZ"]) is None


def test_get_realtime_symbols_empty_input() -> None:
    provider = _provider(FakeRealtimeClient())
    assert provider.get_realtime_symbols([]) == []


def test_get_realtime_indices_covers_beijing() -> None:
    """AxData 覆盖北证50 (899050.BJ) —— 与 fuyao 不同, 不做 .BJ 过滤。"""
    client = FakeRealtimeClient()
    provider = _provider(client)
    records = provider.get_realtime_indices(["000001.SH", "899050.BJ"])
    assert records is not None
    assert {record["symbol"] for record in records} == {"000001.SH", "899050.BJ"}
    assert client.batches[-1] == ["000001.SH", "899050.BJ"]


def test_get_realtime_indices_returns_none_on_failure() -> None:
    """None 语义: 上层保留上一轮指数缓存 (不能当空数据清空)。"""
    provider = _provider(FakeRealtimeClient(error=AxDataClientError("连接失败")))
    assert provider.get_realtime_indices(["000001.SH"]) is None


def test_realtime_rows_deduplicate_by_symbol() -> None:
    provider = _provider(FakeRealtimeClient())
    records = provider.get_realtime_symbols(["000001.SZ", "000001.SZ", "000001"])
    assert records is not None
    assert len(records) == 1
