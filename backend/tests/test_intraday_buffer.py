"""当日分时内存缓冲 (intraday_buffer) 与 /api/kline/minute 当日兜底路径测试。

背景: 当日分钟K无任何数据源可提供 —— LGDB 桥是历史库 (当日须盘后才入库)、
TickFlow 全量分钟能力未授予、fuyao 分钟未接入。唯一能拿到当日价格的是实时
快照轮询, 但快照是某一瞬间的状态。本模块把每轮快照聚合成当日分钟K。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.kline import router
from app.market_time import CN_TZ
from app.services.intraday_buffer import (
    BUCKET_COUNT,
    IntradayBuffer,
    bucket_index,
    bucket_label,
)
from app.tickflow.capabilities import Cap, CapabilityLimits, CapabilitySet

_TODAY = date(2026, 8, 26)  # 周三


def _ms(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 8, 26, hour, minute, second, tzinfo=CN_TZ).timestamp() * 1000)


def _rec(symbol: str, price: float, ts: int, **extra) -> dict:
    return {"symbol": symbol, "last_price": price, "timestamp": ts, **extra}


@pytest.fixture()
def buffer(monkeypatch) -> IntradayBuffer:
    """缓冲内 cn_today 固定为 _TODAY, 与被喂入的快照时间戳同一天。"""
    import app.services.intraday_buffer as buf_mod

    monkeypatch.setattr(buf_mod, "cn_today", lambda: _TODAY)
    return IntradayBuffer()


# ----------------------------------------------------------------------
# 桶映射
# ----------------------------------------------------------------------

@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (9, 29, None),      # 集合竞价, 不在连续竞价
        (9, 30, 0),         # 首根 (竞价根)
        (9, 31, 1),
        (11, 30, 120),      # 上午末根
        (11, 31, None),
        (12, 30, None),     # 午休
        (13, 0, 121),       # 与 13:01 共用桶 (官方无 13:00 标签)
        (13, 1, 121),
        (13, 2, 122),
        (14, 59, 239),
        (15, 0, 240),       # 收盘根
        (15, 1, None),
    ],
)
def test_bucket_index_boundaries(hour: int, minute: int, expected: int | None):
    assert bucket_index(datetime(2026, 8, 26, hour, minute, tzinfo=CN_TZ)) == expected


def test_bucket_index_spans_full_day_without_collision():
    """全天正好 241 个桶, 且桶号与标签一一对应 (无重复标签)。"""
    labels = {bucket_label(_TODAY, idx) for idx in range(BUCKET_COUNT)}
    assert len(labels) == BUCKET_COUNT
    assert bucket_label(_TODAY, 0) == "2026-08-26 09:30:00"
    assert bucket_label(_TODAY, 120) == "2026-08-26 11:30:00"
    assert bucket_label(_TODAY, 121) == "2026-08-26 13:01:00"
    assert bucket_label(_TODAY, 240) == "2026-08-26 15:00:00"
    assert bucket_index(datetime(2026, 8, 26, 15, 0, tzinfo=CN_TZ)) == BUCKET_COUNT - 1


# ----------------------------------------------------------------------
# 聚合口径
# ----------------------------------------------------------------------

def test_accumulates_ohlc_and_incremental_volume(buffer: IntradayBuffer):
    """同一分钟内多轮快照 → 首末价定 open/close, 极值定 high/low, 量额按差值累加。"""
    deltas = {"600000.SH": (100.0, 12345.0)}
    buffer.update([_rec("600000.SH", 10.00, _ms(9, 30, 5))], deltas, _ms(9, 30, 5))
    deltas = {"600000.SH": (40.0, 5000.0)}
    buffer.update([_rec("600000.SH", 10.50, _ms(9, 30, 20))], deltas, _ms(9, 30, 20))
    deltas = {"600000.SH": (10.0, 1000.0)}
    buffer.update([_rec("600000.SH", 9.80, _ms(9, 30, 40))], deltas, _ms(9, 30, 40))

    df = buffer.frame("600000.SH")
    assert df.height == 1
    row = df.to_dicts()[0]
    assert row["datetime"] == "2026-08-26 09:30:00"
    assert row["open"] == 10.00      # 首轮价
    assert row["high"] == 10.50      # 极值
    assert row["low"] == 9.80
    assert row["close"] == 9.80      # 末轮价
    assert row["volume"] == pytest.approx(150.0)   # 100 + 40 + 10 (增量之和)
    assert row["amount"] == pytest.approx(18345.0)


def test_bars_are_split_per_minute_and_ordered(buffer: IntradayBuffer):
    for minute in (31, 30):  # 故意乱序喂入
        buffer.update([_rec("600000.SH", 10.0 + minute, _ms(9, minute, 10))], {}, _ms(9, minute, 10))

    df = buffer.frame("600000.SH")
    assert df["datetime"].to_list() == [
        "2026-08-26 09:30:00",
        "2026-08-26 09:31:00",
    ]
    assert df["close"].to_list() == [10.0 + 30, 10.0 + 31]


def test_volume_defaults_to_zero_when_no_delta(buffer: IntradayBuffer):
    """首轮 / 开盘保护 / 暂停恢复时 quote_service 给空差值 → 量额记 0, 价格照常。"""
    buffer.update([_rec("600000.SH", 10.0, _ms(10, 0))], {}, _ms(10, 0))

    row = buffer.frame("600000.SH").to_dicts()[0]
    assert row["close"] == 10.0
    assert row["volume"] == 0.0
    assert row["amount"] == 0.0


# ----------------------------------------------------------------------
# 边界与生命周期
# ----------------------------------------------------------------------

def test_ignores_out_of_session_and_stale_snapshots(buffer: IntradayBuffer):
    stale_ts = int((datetime(2026, 8, 25, 10, 0, tzinfo=CN_TZ)).timestamp() * 1000)
    buffer.update(
        [
            _rec("600000.SH", 10.0, _ms(9, 20)),    # 集合竞价
            _rec("600000.SH", 10.0, _ms(12, 0)),    # 午休
            _rec("600000.SH", 10.0, _ms(15, 30)),   # 收盘后
            _rec("600000.SH", 10.0, stale_ts),      # 上一交易日的陈旧快照
        ],
        {},
        _ms(15, 30),
    )
    assert buffer.frame("600000.SH").is_empty()
    assert buffer.tracked_symbols() == 0


def test_ignores_records_without_valid_price(buffer: IntradayBuffer):
    buffer.update(
        [
            {"symbol": "600000.SH", "last_price": None, "timestamp": _ms(10, 0)},
            {"symbol": "600000.SH", "last_price": 0, "timestamp": _ms(10, 0)},
            {"symbol": None, "last_price": 10.0, "timestamp": _ms(10, 0)},
        ],
        {},
        _ms(10, 0),
    )
    assert buffer.frame("600000.SH").is_empty()


def test_falls_back_to_fetch_time_when_timestamp_missing(buffer: IntradayBuffer):
    buffer.update([{"symbol": "600000.SH", "last_price": 10.0}], {}, _ms(10, 0))
    row = buffer.frame("600000.SH").to_dicts()[0]
    assert row["datetime"] == "2026-08-26 10:00:00"


def test_cross_day_clears_previous_session(buffer: IntradayBuffer):
    import app.services.intraday_buffer as buf_mod

    buffer.update([_rec("600000.SH", 10.0, _ms(10, 0))], {}, _ms(10, 0))
    assert not buffer.frame("600000.SH").is_empty()

    next_day = _TODAY + timedelta(days=1)
    monkeypatch_target = buf_mod
    original = monkeypatch_target.cn_today
    monkeypatch_target.cn_today = lambda: next_day
    try:
        # 跨日后 frame 直接判空 (旧数据不得被当成今日分时)
        assert buffer.frame("600000.SH").is_empty()
        assert buffer.stats()["symbols"] == 0
        buffer.update([_rec("600000.SH", 11.0, _ms(10, 0))], {}, _ms(10, 0))
    finally:
        monkeypatch_target.cn_today = original


def test_unknown_symbol_returns_empty(buffer: IntradayBuffer):
    buffer.update([_rec("600000.SH", 10.0, _ms(10, 0))], {}, _ms(10, 0))
    assert buffer.frame("000001.SZ").is_empty()


# ----------------------------------------------------------------------
# 接口集成: 当日本地无数据 → 走内存缓冲
# ----------------------------------------------------------------------

def _snapshot_records(price: float, volume: float, amount: float, ts: int) -> list[dict]:
    """一条完整的全市场股票快照 (字段集与 quote_service 解析结果一致)。"""
    return [{
        "symbol": "600000.SH",
        "name": "浦发银行",
        "last_price": price,
        "prev_close": 9.90,
        "open": 9.95,
        "high": price,
        "low": price,
        "volume": volume,
        "amount": amount,
        "change_pct": 0.01,
        "change_amount": 0.10,
        "amplitude": 0.01,
        "turnover_rate": 0.5,
        "timestamp": ts,
        "session": "continuous",
    }]


def test_quote_service_round_feeds_buffer(monkeypatch):
    """接线测试: quote_service 每轮快照后把聚合结果写进缓冲 (复用累计量差值)。

    今天休市无法实盘验证, 这里用假快照喂真实轮询处理链路 (不写盘: repo/app_state
    均为 None), 断言两轮后的分钟K与量额增量。
    """
    import app.services.intraday_buffer as buf_mod
    import app.services.quote_service as qs_mod
    from app.services.quote_service import QuoteService

    now = datetime(2026, 8, 26, 10, 5, tzinfo=CN_TZ)  # 周三上午连续竞价
    monkeypatch.setattr(qs_mod, "cn_now", lambda: now)
    monkeypatch.setattr(qs_mod, "cn_today", lambda: _TODAY)
    monkeypatch.setattr(buf_mod, "cn_today", lambda: _TODAY)
    monkeypatch.setattr(qs_mod, "_persist_last_fetch", lambda *_a, **_k: None)

    qs = QuoteService()
    qs._update_volume_delta(_snapshot_records(10.00, 5000.0, 50_000.0, _ms(10, 4, 30)), _ms(10, 4, 30))
    qs._process_full_market_records(
        _snapshot_records(10.00, 5000.0, 50_000.0, _ms(10, 4, 30)),
        t0=0.0, now_ts=0.0,
    )
    qs._process_full_market_records(
        _snapshot_records(10.20, 5300.0, 53_000.0, _ms(10, 4, 50)),
        t0=0.0, now_ts=0.0,
    )

    df = qs.intraday_buffer.frame("600000.SH")
    assert df.height == 1
    row = df.to_dicts()[0]
    assert row["datetime"] == "2026-08-26 10:04:00"
    assert row["open"] == 10.00
    assert row["close"] == 10.20
    assert row["volume"] == pytest.approx(300.0)   # 5300 - 5000 (增量, 非累计值)
    assert row["amount"] == pytest.approx(3000.0)
    assert qs.status()["intraday_buffer"]["symbols"] == 1


class _FakeRepo:
    # /api/kline/minute 需要 repo.store.data_dir 判定分钟基准 (raw / forward),
    # 见 app/services/minute_adjust.minute_basis_is_raw (仅探一个标记文件)。
    store = SimpleNamespace(data_dir=Path("/tmp/tsp-intraday-test-store"))

    def resolve_asset_type(self, symbol: str) -> str:
        return "stock"

    def get_instruments(self) -> pl.DataFrame:
        return pl.DataFrame({"symbol": [], "name": [], "total_shares": [], "float_shares": []})

    def get_daily_closes(self, asset_type, symbol, start, end):
        return pl.DataFrame({"date": [], "close": []})

    def get_minute(self, symbol, trade_date, asset_type="stock") -> pl.DataFrame:
        return pl.DataFrame()  # 当日本地分区不存在

    def latest_daily_date(self) -> date | None:
        return None  # 测试桩: 无历史日线

    def latest_minute_date(self, symbol: str, asset_type: str = "stock") -> date | None:
        return None  # 测试桩: 无历史分钟K


class _FakeQuoteService:
    def __init__(self, buffer: IntradayBuffer) -> None:
        self.intraday_buffer = buffer


def _client(buffer: IntradayBuffer | None) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _FakeRepo()
    app.state.capabilities = CapabilitySet({Cap.KLINE_MINUTE_BY_SYMBOL: CapabilityLimits()})
    if buffer is not None:
        app.state.quote_service = _FakeQuoteService(buffer)
    return TestClient(app)


def test_minute_api_serves_today_from_buffer(monkeypatch, buffer: IntradayBuffer):
    """当日本地无分区时, /api/kline/minute 返回缓冲里的当日分时 (source=live)。"""
    import app.api.kline as kline_api

    buffer.update([_rec("600000.SH", 10.0, _ms(10, 0))], {}, _ms(10, 0))

    monkeypatch.setattr(kline_api, "cn_today", lambda: _TODAY)
    monkeypatch.setattr(kline_api, "cn_now", lambda: datetime(2026, 8, 26, 10, 1, tzinfo=CN_TZ))
    monkeypatch.setattr(kline_api, "in_continuous_session", lambda: False)

    def _must_not_be_called(*args, **kwargs):
        raise AssertionError("缓冲有数据时不应再走实时拉取")

    monkeypatch.setattr(kline_api.kline_sync, "fetch_minute_single", _must_not_be_called)

    resp = _client(buffer).get("/api/kline/minute", params={"symbol": "600000.SH"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["source"] == "live"
    assert body["date"] == "2026-08-26"
    assert [r["datetime"] for r in body["rows"]] == ["2026-08-26 10:00:00"]


def test_minute_api_without_buffer_falls_back_to_existing_path(monkeypatch):
    """未装配行情服务 (最小化 app) 时行为不变: 缓冲缺席 → 原有实时拉取路径。"""
    import app.api.kline as kline_api

    monkeypatch.setattr(kline_api, "cn_today", lambda: _TODAY)
    monkeypatch.setattr(kline_api, "in_continuous_session", lambda: False)

    def _fake_fetch(symbol, trade_date, asset_type="stock", *, capset, raw_basis=False):
        return pl.DataFrame({
            "datetime": [datetime(2026, 8, 26, 9, 59)],
            "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
            "volume": [1.0], "amount": [1.0],
        })

    monkeypatch.setattr(kline_api.kline_sync, "fetch_minute_single", _fake_fetch)

    body = _client(None).get("/api/kline/minute", params={"symbol": "600000.SH"}).json()
    assert body["source"] == "live"
    # 兜底路径的 rows 是 polars → dict 原样返回, datetime 由 FastAPI 编码
    assert body["rows"][0]["datetime"].startswith("2026-08-26T09:59")
