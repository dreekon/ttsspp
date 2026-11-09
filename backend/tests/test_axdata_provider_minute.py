"""AxData 分钟 provider 契约测试 (fixture 驱动, 不联网)。

关键验收 (设计 T-05):
- `minute` 取 20261106 `000001.SZ` 得 242 根, `datetime` 为 09:30~15:00 北京墙钟 naive;
- `full_minute` 当日 AxData 未 ingest 时**如实返回空**并标注覆盖起点 2025-01-02, 不伪造;
- `plugin.yaml` 声明 `minute`/`full_minute` 但**不声明 `adj_factor`** (累积因子混链会指数放大)。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest
import yaml

from app.plugins.axdata import mapping
from app.plugins.axdata.provider import MINUTE_COVERAGE_START, AxDataConfig, AxDataProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"
PLUGIN_YAML = Path(__file__).resolve().parents[1] / "app" / "plugins" / "axdata" / "plugin.yaml"
TRADE_DAY = date(2026, 11, 6)


def _rows(name: str = "query_minute.json") -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


class FakeMinuteClient:
    def __init__(self, *, rows: list[dict] | None = None) -> None:
        self.rows = rows if rows is not None else _rows()
        self.calls: list[tuple[str, str, str]] = []

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append((table, start_date, end_date))
        window = [
            row for row in self.rows
            if (start_date is None or str(row.get("trade_date")) >= start_date)
            and (end_date is None or str(row.get("trade_date")) <= end_date)
        ]
        if window:
            yield window

    def close(self) -> None:
        pass


def _provider(client: FakeMinuteClient | None = None) -> AxDataProvider:
    return AxDataProvider(client=client or FakeMinuteClient())


# ---------------------------------------------------------------- minute
def test_get_minute_returns_242_bars_beijing_wallclock() -> None:
    provider = _provider()
    frame = provider.get_minute(
        ["000001.SZ"], datetime(2026, 11, 6, 0, 0), datetime(2026, 11, 6, 23, 59),
    )
    assert frame.height == 242
    assert frame.columns == list(mapping.MINUTE_OUT_COLS)
    assert frame.schema["datetime"] == pl.Datetime("us")
    assert frame["datetime"].min() == datetime(2026, 11, 6, 9, 30)
    assert frame["datetime"].max() == datetime(2026, 11, 6, 15, 0)
    assert frame.schema["datetime"] == pl.Datetime("us"), "分钟契约是北京墙钟 naive (无时区)"
    first = frame.row(0, named=True)
    assert first["volume"] == pytest.approx(7527)
    assert first["amount"] == pytest.approx(8_746_374)


def test_iter_minute_yields_per_day_chunk_and_matches_get_minute() -> None:
    """流式入口按「日 × 标的块」逐帧产出, 宿主据此边拉边落盘。

    持久化路径 (sync_and_persist_minute) 只消费 iter_minute; 若这里退化成
    一次性整帧, 中途重启就会丢掉整轮进度。同时锁定两条入口结果一致。
    """
    provider = _provider()
    start, end = datetime(2026, 11, 5, 0, 0), datetime(2026, 11, 6, 23, 59)
    frames = list(provider.iter_minute(["000001.SZ"], start, end))
    # 夹具只有 11-06 的数据: 空日不产帧, 宿主无需判空即可直接落盘。
    assert len(frames) == 1
    assert not frames[0].is_empty()
    streamed = pl.concat(frames, how="diagonal_relaxed").sort(["symbol", "datetime"])
    assert streamed.equals(provider.get_minute(["000001.SZ"], start, end))


def test_iter_minute_yields_one_frame_per_symbol_chunk(monkeypatch) -> None:
    """分批由源自己决定: 每块一次请求一帧, 宿主不再二次拆批。"""
    import app.plugins.axdata.provider as axdata_provider

    monkeypatch.setattr(axdata_provider, "MINUTE_SYMBOL_CHUNK", 1)
    client = FakeMinuteClient()
    provider = _provider(client)
    frames = list(provider.iter_minute(
        ["000001.SZ", "000001.SZ"], datetime(2026, 11, 6), datetime(2026, 11, 6),
    ))
    assert len(client.calls) == 1, "重复标的应先去重再分块"
    assert len(frames) == 1


def test_iter_minute_propagates_request_failure() -> None:
    """请求失败必须上抛, 不能被当成「无数据」静默跳过全市场。"""
    from app.data_providers.base import ProviderRequestError

    class BrokenClient(FakeMinuteClient):
        def query_paged(self, *args, **kwargs):
            raise ProviderRequestError("上游 500")
            yield  # pragma: no cover

    stream = _provider(BrokenClient()).iter_minute(
        ["000001.SZ"], datetime(2026, 11, 6), datetime(2026, 11, 6),
    )
    with pytest.raises(ProviderRequestError):
        list(stream)




def test_get_minute_reports_progress() -> None:
    provider = _provider()
    progress: list[tuple[int, int]] = []
    provider.get_minute(
        ["000001.SZ"], datetime(2026, 11, 5), datetime(2026, 11, 6, 23, 59),
        on_chunk_done=lambda cur, total: progress.append((cur, total)),
    )
    assert progress[-1][0] == progress[-1][1] == len(progress)


def test_get_minute_before_coverage_start_returns_empty_without_requests() -> None:
    """上游分钟数据只到 2025-01-02; 更早窗口如实空手而归, 且不发无谓请求。"""
    client = FakeMinuteClient()
    provider = _provider(client)
    frame = provider.get_minute(["000001.SZ"], datetime(2024, 1, 2), datetime(2024, 1, 10))
    assert frame.is_empty()
    assert frame.columns == list(mapping.MINUTE_OUT_COLS)
    assert client.calls == []


def test_get_minute_clamps_window_to_coverage_start() -> None:
    """窗口跨覆盖起点时, 只取覆盖范围内 (不伪造 2025-01-02 之前的数据)。"""
    client = FakeMinuteClient()
    provider = _provider(client)
    provider.get_minute(["000001.SZ"], datetime(2024, 12, 30), datetime(2025, 1, 3))
    assert client.calls
    assert all(start >= "20250102" for _table, start, _end in client.calls)
    assert date(2025, 1, 2) == MINUTE_COVERAGE_START


def test_get_minute_unsupported_freq_returns_empty() -> None:
    """AxData 只有 1m; 5m 不在 provider 内自行聚合 (会掩盖口径问题)。"""
    provider = _provider()
    assert provider.get_minute(
        ["000001.SZ"], datetime(2026, 11, 6), datetime(2026, 11, 6, 23, 59), freq="5m",
    ).is_empty()


def test_get_minute_empty_symbols() -> None:
    assert _provider().get_minute([], datetime(2026, 11, 6), datetime(2026, 11, 6)).is_empty()


def test_get_minute_reversed_window() -> None:
    assert _provider().get_minute(
        ["000001.SZ"], datetime(2026, 11, 7), datetime(2026, 11, 6),
    ).is_empty()


# ---------------------------------------------------------------- full_minute
def test_get_intraday_batch_returns_today_when_ingested(monkeypatch) -> None:
    from app.plugins.axdata import provider as provider_module

    monkeypatch.setattr(provider_module, "cn_today", lambda: TRADE_DAY)
    provider = _provider()
    provider._equity_universe = lambda: ["000001.SZ"]  # type: ignore[method-assign]
    frame = provider.get_intraday_batch()
    assert frame.height == 242
    assert frame["datetime"].dt.date().unique().to_list() == [TRADE_DAY]


def test_get_intraday_batch_returns_empty_when_not_ingested(monkeypatch) -> None:
    """AxData 当日未 ingest → **如实返回空**, 绝不伪造 (T-05 允许的降级)。"""
    from app.plugins.axdata import provider as provider_module

    monkeypatch.setattr(provider_module, "cn_today", lambda: date(2026, 11, 7))
    provider = _provider()
    provider._equity_universe = lambda: ["000001.SZ"]  # type: ignore[method-assign]
    frame = provider.get_intraday_batch()
    assert frame.is_empty()
    assert frame.columns == list(mapping.MINUTE_OUT_COLS)


def test_get_intraday_batch_empty_universe() -> None:
    provider = _provider()
    provider._equity_universe = lambda: []  # type: ignore[method-assign]
    assert provider.get_intraday_batch().is_empty()




# ---------------------------------------------------------------- 能力声明
def test_plugin_yaml_declares_expected_datasets() -> None:
    manifest = yaml.safe_load(PLUGIN_YAML.read_text(encoding="utf-8"))
    datasets = manifest["datasets"]
    assert "minute" in datasets
    assert "full_minute" in datasets
    assert "daily" in datasets
    assert "realtime" in datasets
    # adj_factor 走 fuyao 事件 dump 自算单事件比值, 不是 AxData 现成的累积因子表
    # (那两条通道实测都不可用, 见 provider.get_adj_factors 的说明)。
    assert "adj_factor" in datasets
    assert manifest["runtime"] == "none"
    assert manifest["entry"] == "app.plugins.axdata.provider:AxDataProvider"
    assert manifest["check"] == "app.plugins.axdata.provider:availability"


def test_config_shim_exposes_declared_datasets() -> None:
    """loader.provider_has_dataset 读 config.datasets, 必须与 plugin.yaml 一致。"""
    datasets = set(AxDataConfig().datasets)
    manifest = yaml.safe_load(PLUGIN_YAML.read_text(encoding="utf-8"))
    assert datasets == set(manifest["datasets"])
