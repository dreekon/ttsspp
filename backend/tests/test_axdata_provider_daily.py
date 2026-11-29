"""AxData 日K provider 契约测试 (fixture 驱动, 完全不联网)。

关键验收 (设计 T-03):
- 只出 canonical 8 列 (多一列都会被 `_persist_daily_chunks` 原样写进新分区);
- 明确失败抛 `ProviderRequestError`, **不得返回「成功的空表」**(AC-8);
- `asset_type="index"` 空手而归 (AxData daily 无指数行) → 上层回退原源;
- 按日期窗口流式产出, `on_chunk_done` 进度回调正确。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import polars as pl
import pytest

from app.data_providers.base import ProviderRequestError
from app.data_providers.normalizer import DAILY_COLS
from app.plugins.axdata import mapping
from app.plugins.axdata.client import AxDataClientError
from app.plugins.axdata.provider import AxDataProvider

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "axdata"
START = datetime(2026, 11, 2)
END = datetime(2026, 11, 6)


def _rows(name: str) -> list[dict]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))["data"]


class FakeDailyClient:
    """假 AxDataClient: 按 `daily`/`index_daily`/`minute` 表返回抓包 fixture, 记录调用窗口。"""

    def __init__(
        self,
        *,
        rows: list[dict] | None = None,
        index_rows: list[dict] | None = None,
        minute_rows: list[dict] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.rows = rows or []
        self.index_rows = index_rows or []
        self.minute_rows = minute_rows or []
        self.error = error
        self.calls: list[tuple[str, str, str]] = []
        self.closed = False

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append((table, start_date, end_date))
        if self.error is not None:
            raise self.error
        if table == "daily":
            data = self.rows
        elif table == "index_daily":
            data = self.index_rows
        else:
            data = self.minute_rows
        # 与真实服务同语义: start_date/end_date 为闭区间的 YYYYMMDD 字符串
        window = [
            row for row in data
            if (start_date is None or str(row.get("trade_date")) >= start_date)
            and (end_date is None or str(row.get("trade_date")) <= end_date)
        ]
        if window:
            yield window

    def query(self, table, *, fields, filters=None, start_date=None, end_date=None, limit=100_000):
        if self.error is not None:
            raise self.error
        return [], 0

    def close(self) -> None:
        self.closed = True


def _provider(**kwargs) -> AxDataProvider:
    return AxDataProvider(client=FakeDailyClient(**kwargs))


# ---------------------------------------------------------------- 正常路径
def test_get_daily_returns_canonical_columns_only() -> None:
    provider = _provider(rows=_rows("query_daily.json"))
    frame = provider.get_daily(["000001.SZ"], START, END)
    assert frame.height == 5
    assert frame.columns == list(mapping.DAILY_OUT_COLS)
    # canonical schema 是 DAILY_COLS 的子集, 且绝不多出 pre_close/pct_chg 等列
    assert set(frame.columns) <= set(DAILY_COLS)
    assert "pre_close" not in frame.columns
    assert "quote_ts" not in frame.columns
    assert frame.schema["date"] == pl.Date


def test_get_daily_values_match_axdata_direct_query() -> None:
    """AC-1 的单测版: 经 provider 取到的是 AxData 直查的同一份数字。"""
    provider = _provider(rows=_rows("query_daily.json"))
    frame = provider.get_daily(["000001.SZ"], START, END).sort("date")
    assert frame["date"].to_list() == [
        date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6),
    ]
    last = frame.row(-1, named=True)
    assert last["close"] == pytest.approx(11.81)
    assert last["volume"] == pytest.approx(1_640_276)
    assert last["amount"] == pytest.approx(1_927_310_000)


def test_iter_daily_reports_progress_per_window() -> None:
    """跨 678 天窗口 (单标的窗口放大到 365 天) → 2 个窗口, on_chunk_done 次数与之一致。"""
    provider = _provider(rows=_rows("query_daily.json"))
    progress: list[tuple[int, int]] = []
    frames = list(provider.iter_daily(
        ["000001.SZ"], datetime(2025, 1, 1), datetime(2026, 11, 9),
        on_chunk_done=lambda cur, total: progress.append((cur, total)),
    ))
    assert frames
    assert progress
    assert progress[-1][0] == progress[-1][1] == len(progress) == 2
    assert [c[0] for c in progress] == list(range(1, len(progress) + 1))


@pytest.mark.parametrize(
    ("symbol_count", "expected"),
    [
        (1, 365),        # 单标的: 一年一窗 (250 行)
        (50, 365),       # 50 只 × 250 行 = 1.25 万行, 仍可一年一窗
        (400, 250),      # 40 万/年 → 缩到 250 天
        (4000, 25),      # 全市场量级 → 25 天
        (7596, 17),      # 全市场实测行数 → 落回设计取值 17
        (20000, 17),     # 极端情况不低于 17 天 (触顶由切窗兜底)
    ],
)
def test_daily_window_days_scales_with_symbol_count(symbol_count: int, expected: int) -> None:
    from app.plugins.axdata.provider import _daily_window_days

    assert _daily_window_days(symbol_count) == expected


def test_iter_daily_queries_one_window_for_short_range() -> None:
    client = FakeDailyClient(rows=_rows("query_daily.json"))
    provider = AxDataProvider(client=client)
    list(provider.iter_daily(["000001.SZ"], START, END))
    assert len([c for c in client.calls if c[0] == "daily"]) == 1
    assert client.calls[0][1:] == ("20261102", "20261106")


def test_get_daily_filters_halt_days() -> None:
    """停牌日 (open/high=0 或 vol/amount=0) 必须过滤, 不能落成假蜡烛。"""
    rows = [
        {"ts_code": "000001.SZ", "trade_date": "20261105", "open": 11.71, "high": 11.77,
         "low": 11.56, "close": 11.64, "vol": 1228997, "amount": 1429430000, "vol_unit": "lot"},
        {"ts_code": "000001.SZ", "trade_date": "20261106", "open": 0.0, "high": 0.0,
         "low": 11.57, "close": 11.81, "vol": 0, "amount": 0, "vol_unit": "lot"},
    ]
    frame = AxDataProvider(client=FakeDailyClient(rows=rows)).get_daily(["000001.SZ"], START, END)
    assert frame.height == 1
    assert frame["date"][0] == date(2026, 11, 5)


def test_get_daily_symbols_are_normalized() -> None:
    """入参裸码/错后缀都要经 symbol_codec 归一后再查 (北交所优先)。"""
    rows = [{"ts_code": "920000.BJ", "trade_date": "20261106", "open": 11.2, "high": 11.3,
             "low": 11.1, "close": 11.24, "vol": 5819, "amount": 6_563_914, "vol_unit": "lot"}]
    client = FakeDailyClient(rows=rows)
    provider = AxDataProvider(client=client)
    captured: list[list[str]] = []

    class Spy(FakeDailyClient):
        def query_paged(self, table, *, fields, filters=None, **kwargs):
            captured.append(list((filters or {}).get("ts_code") or []))
            yield from super().query_paged(table, fields=fields, filters=filters, **kwargs)

    provider = AxDataProvider(client=Spy(rows=rows))
    frame = provider.get_daily(["920000", "920000.SH"], START, END)
    assert captured == [["920000.BJ"]]
    assert frame["symbol"].to_list() == ["920000.BJ"]
    assert client.closed is False  # 未 close, 由 loader 统一管理生命周期


# ---------------------------------------------------------------- 边界与失败
def test_empty_window_returns_empty_frame_not_error() -> None:
    """`meta.count == 0` 是合法空窗口 (停牌/休市), 不能抛错。"""
    frame = AxDataProvider(client=FakeDailyClient(rows=[])).get_daily(["000001.SZ"], START, END)
    assert frame.is_empty()
    assert frame.columns == list(mapping.DAILY_OUT_COLS)


def test_provider_error_propagates_never_silent_empty() -> None:
    """AC-8: 连通失败必须抛 ProviderRequestError, 绝不产出「成功的空表」。"""
    provider = AxDataProvider(client=FakeDailyClient(error=AxDataClientError("AxData API 无法连接")))
    with pytest.raises(ProviderRequestError):
        provider.get_daily(["000001.SZ"], START, END)


def test_iter_daily_propagates_error_on_first_window() -> None:
    provider = AxDataProvider(client=FakeDailyClient(error=AxDataClientError("连接失败")))
    with pytest.raises(ProviderRequestError):
        list(provider.iter_daily(["000001.SZ"], START, END))


def test_vol_unit_change_penetrates_provider_instead_of_empty_frame() -> None:
    """vol_unit 不再是 lot → 异常必须穿透 provider, 不能被吞成空 DataFrame。

    provider.py 里 `mapping.daily_from_rows` 的调用点没有任何 try/except
    (iter_daily 内直接调用), 因此 `AxDataUnitError` 会原样冒到同步任务,
    任务落 failed 且原因可见 —— 这正是「上游换口径」应有的表现。
    """
    rows = [{"ts_code": "000001.SZ", "trade_date": "20261106", "open": 11.64, "high": 11.85,
             "low": 11.57, "close": 11.81, "vol": 164_027_600, "amount": 1_927_307_591,
             "vol_unit": "share"}]
    provider = AxDataProvider(client=FakeDailyClient(rows=rows))
    with pytest.raises(mapping.AxDataUnitError) as excinfo:
        provider.get_daily(["000001.SZ"], START, END)
    assert "share" in str(excinfo.value)
    # 也不能以「首帧成功、后续静默」的方式半途收场
    with pytest.raises(mapping.AxDataUnitError):
        list(provider.iter_daily(["000001.SZ"], START, END))


def test_index_asset_type_uses_index_daily_table() -> None:
    """指数走独立 index_daily 表 (2026-11-17 起), 不再空手而归回退原源。"""
    index_rows = [
        {"ts_code": "000001.SH", "trade_date": "20261105", "open": 3658.72, "high": 3670.0,
         "low": 3630.0, "close": 3634.35, "vol": 472_293_660, "amount": 5.4e11,
         "vol_unit": "lot", "name": "上证指数", "index_type": "official_index", "source": "fuyao"},
    ]
    client = FakeDailyClient(rows=_rows("query_daily.json"), index_rows=index_rows)
    provider = AxDataProvider(client=client)
    frame = provider.get_daily(["000001.SH"], START, END, asset_type="index")

    assert frame.height == 1
    assert frame.columns == list(mapping.DAILY_OUT_COLS)
    assert frame["close"][0] == pytest.approx(3634.35)
    assert frame["volume"][0] == pytest.approx(472_293_660)
    # 只查 index_daily, 不碰 daily
    assert {table for table, _, _ in client.calls} == {"index_daily"}


def test_index_daily_keeps_zero_volume_bar() -> None:
    """债券/货币指数无成交日仍有有效点位, 不能被停牌判据丢弃。

    2026-11-13 399299.SZ 深信中低: volume=0 但 open=high=low=close=253.089。
    指数点位是编制方发布的合成值, 不是成交明细。
    """
    index_rows = [
        {"ts_code": "399299.SZ", "trade_date": "20261105", "open": 253.089, "high": 253.089,
         "low": 253.089, "close": 253.089, "vol": 0, "amount": 0, "vol_unit": "lot",
         "name": "深信中低", "index_type": "official_index", "source": "fuyao"},
    ]
    frame = AxDataProvider(
        client=FakeDailyClient(index_rows=index_rows)
    ).get_daily(["399299.SZ"], START, END, asset_type="index")

    assert frame.height == 1
    assert frame["close"][0] == pytest.approx(253.089)
    assert frame["volume"][0] == pytest.approx(0.0)


def test_etf_asset_type_is_supported() -> None:
    """AxData daily 覆盖 ETF/LOF (实测 510050.SH/161725.SZ 均有行), 与股票同路径。"""
    rows = [{"ts_code": "510050.SH", "trade_date": "20261106", "open": 2.891, "high": 2.906,
             "low": 2.88, "close": 2.902, "vol": 6_231_907, "amount": 1_805_510_000, "vol_unit": "lot"}]
    frame = AxDataProvider(client=FakeDailyClient(rows=rows)).get_daily(
        ["510050.SH"], START, END, asset_type="etf",
    )
    assert frame.height == 1
    assert frame["close"][0] == pytest.approx(2.902)
    assert frame["volume"][0] == pytest.approx(6_231_907)


def test_empty_symbols_short_circuit() -> None:
    provider = _provider(rows=_rows("query_daily.json"))
    assert provider.get_daily([], START, END).is_empty()
    assert list(provider.iter_daily([], START, END)) == []


def test_unresolvable_symbols_short_circuit() -> None:
    provider = _provider(rows=_rows("query_daily.json"))
    assert provider.get_daily(["abc", "12345"], START, END).is_empty()


def test_reversed_window_short_circuit() -> None:
    provider = _provider(rows=_rows("query_daily.json"))
    assert provider.get_daily(["000001.SZ"], END, START).is_empty()


# ---------------------------------------------------------------- 设置页试拉
def test_test_dataset_daily_preview() -> None:
    provider = _provider(rows=_rows("query_daily.json"))
    result = provider.test_dataset("daily", ["000001.SZ"])
    assert result["provider"] == "axdata"
    assert result["rows"] == 5
    assert result["columns"] == list(mapping.DAILY_OUT_COLS)
    assert result["preview"][0]["date"] == "2026-11-02"  # date 已 JSON 序列化


def test_test_dataset_reports_error_without_raising() -> None:
    provider = AxDataProvider(client=FakeDailyClient(error=AxDataClientError("AxData API 无法连接")))
    result = provider.test_dataset("daily", ["000001.SZ"])
    assert result["rows"] == 0
    assert "无法连接" in result["error"]


def test_test_dataset_unknown_dataset() -> None:
    """未声明的数据集如实报错, 不假装成功。"""
    provider = _provider(rows=[])
    result = provider.test_dataset("index", ["000001.SH"])
    assert result["rows"] == 0
    assert "index" in result["error"]


# ---------------------------------------------------------------- 任务层 (AC-8 / T-03 ④)
def _patch_routing(monkeypatch, provider: AxDataProvider) -> None:
    """把日K路由指向本 provider 的实例 (避免依赖真实的插件注册状态)。"""
    from app.data_providers import custom as custom_sources
    from app.services import preferences

    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "axdata")
    monkeypatch.setattr(
        custom_sources, "provider_has_dataset",
        lambda name, dataset: name == "axdata" and dataset == "daily",
    )
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: provider)


def test_sync_task_fails_loudly_instead_of_zero_row_success(tmp_path, monkeypatch) -> None:
    """AC-8 (任务层): AxData 停服 → 日K同步抛错, **不得返回 0 行成功**。

    `sync_and_persist_daily_batch` 的迭代器在第一个 chunk 就抛; staging 里不会留下
    任何 parquet, 调用方 (daily_pipeline) 据此把本 stage 记为 failed。
    """
    from types import SimpleNamespace

    from app.services import kline_sync
    from app.tickflow.capabilities import CapabilitySet

    failing = AxDataProvider(
        client=FakeDailyClient(error=AxDataClientError("AxData API 无法连接 (127.0.0.1:8666)")),
    )
    _patch_routing(monkeypatch, failing)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    with pytest.raises(ProviderRequestError):
        kline_sync.sync_and_persist_daily_batch(["000001.SZ"], repo, CapabilitySet())

    assert not list(tmp_path.glob("kline_daily/**/*.parquet")), "失败轮不得落盘任何行"


def test_persisted_partition_has_only_canonical_columns(tmp_path, monkeypatch) -> None:
    """T-03 验收④: 落盘分区列与 `kline_daily` schema 一致, 无 pre_close 等多余列。

    走真实 `_persist_daily_chunks` 路径 (新分区时不经过 normalize_frame),
    因此这条用例直接证明 `get_daily` 的列裁剪是有效的。
    """
    from app.services import kline_sync
    from app.tickflow.capabilities import CapabilitySet
    from app.tickflow.repository import DataStore, KlineRepository

    provider = AxDataProvider(client=FakeDailyClient(rows=_rows("query_daily.json")))
    _patch_routing(monkeypatch, provider)
    # 官方 v0.4.1 起发布路径走 repo.append_daily(owner 守卫), 需真实仓库。
    repo = KlineRepository(DataStore(tmp_path, defer_database=True))

    written = kline_sync.sync_and_persist_daily_batch(["000001.SZ"], repo, CapabilitySet())
    assert written == 5

    partitions = sorted(tmp_path.glob("kline_daily/date=*/part.parquet"))
    assert len(partitions) == 5, "每个交易日一个分区"
    for path in partitions:
        frame = pl.read_parquet(path)
        assert set(frame.columns) <= set(DAILY_COLS), f"{path.name} 混入多余列: {frame.columns}"
        assert "pre_close" not in frame.columns
        assert "pct_chg" not in frame.columns
        assert frame.height == 1
        assert frame["symbol"].to_list() == ["000001.SZ"]


def test_switching_provider_changes_data_source_stamp(tmp_path, monkeypatch) -> None:
    """AC-4 的生效机制: 路由一改 stamp 就变, quote_service 同轮放弃旧结果, 无需重启。

    只在临时目录里改 preferences, 不碰生产配置。
    """
    import json as jsonlib

    from app.config import settings
    from app.services import preferences

    user_data = tmp_path / "user_data"
    user_data.mkdir()
    path = user_data / "preferences.json"
    path.write_text(jsonlib.dumps({"daily_data_provider": "axdata"}), encoding="utf-8")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "_cache", None, raising=False)
    monkeypatch.setattr(preferences, "_cache_sig", None, raising=False)
    before = preferences.data_source_stamp()

    path.write_text(jsonlib.dumps({"daily_data_provider": "fuyao"}), encoding="utf-8")
    after = preferences.data_source_stamp()
    assert before != after, "切换数据源必须改变 data_source_stamp (热生效的前提)"
    assert preferences.get_daily_data_provider() in ("fuyao", "tickflow")

