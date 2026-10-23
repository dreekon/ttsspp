"""ETF/LOF 实时分时走 gtimg 前置源 (2026-10-23)。

背景: `fetch_minute_single` 的 gtimg 前置源原限定 `asset_type == "stock"`,
导致 ETF/LOF 的盘中分时只能走 lgdb 适配层, 而 lgdb 对 LOF 覆盖残缺
(停牌/低流动性标的当天无键) → 盘中查 LOF 分时返空。

放开后 ETF/LOF 与股票走同一条实时链路; 停牌标的就如实返空 (源头确实无数据),
不再靠「根数阈值」猜。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.market_time import CN_TZ
from app.services import kline_sync


def _today() -> date:
    return datetime.now(CN_TZ).date()


def _fake_gt_rows(symbol: str, n: int = 3) -> list[dict]:
    day = _today()
    return [
        {
            "symbol": symbol,
            "datetime": f"{day} 09:{30 + i:02d}:00",
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05,
            "volume": 100.0, "amount": 105.0,
        }
        for i in range(n)
    ]


def test_gtimg_live_source_serves_stock_and_etf(monkeypatch):
    """stock 与 etf 都必须能命中 gtimg 前置源 (同一条实时链路)。"""
    called: list[str] = []

    def fake_fetch(symbol):
        called.append(symbol)
        return _fake_gt_rows(symbol)

    monkeypatch.setattr(
        "app.services.gtimg_minute.fetch_minute_bars_with_amount", fake_fetch,
    )
    # 前置源命中即 return, 后续 custom/TickFlow 链路不应被触达
    monkeypatch.setattr(
        kline_sync, "_try_custom_minute",
        lambda *a, **k: pytest.fail("gtimg 命中后不应再走 custom 链路"),
    )

    for asset_type in ("stock", "etf"):
        called.clear()
        df = kline_sync.fetch_minute_single(
            "510300.SH", _today(), asset_type=asset_type,
            capset=kline_sync.CapabilitySet({}),
        )
        assert called == ["510300.SH"], f"{asset_type} 未命中 gtimg 前置源"
        assert not df.is_empty()
        assert set(df["symbol"].to_list()) == {"510300.SH"}


def test_gtimg_live_source_not_used_for_index(monkeypatch):
    """指数走独立链路 /api/index/minute, 不应被 gtimg 前置源接管。"""
    monkeypatch.setattr(
        "app.services.gtimg_minute.fetch_minute_bars_with_amount",
        lambda symbol: pytest.fail("index 不应走 gtimg 分钟前置源"),
    )
    # 走到 custom/TickFlow 即可 (返回空是允许的)
    try:
        kline_sync.fetch_minute_single(
            "000001.SH", _today(), asset_type="index",
            capset=kline_sync.CapabilitySet({}),
        )
    except Exception:
        pass


def test_gtimg_live_source_skips_history_beyond_window(monkeypatch):
    """mkline 窗口 ≈1.3 天, 更早的历史日不走实时源 (应落回本地/其它链路)。"""
    called: list[str] = []

    def fake_fetch(symbol):
        called.append(symbol)
        return _fake_gt_rows(symbol)

    monkeypatch.setattr(
        "app.services.gtimg_minute.fetch_minute_bars_with_amount", fake_fetch,
    )
    monkeypatch.setattr(
        kline_sync, "_try_custom_minute", lambda *a, **k: (pl.DataFrame(), True),
    )
    old_day = _today() - timedelta(days=10)
    kline_sync.fetch_minute_single(
        "510300.SH", old_day, asset_type="etf",
        capset=kline_sync.CapabilitySet({}),
    )
    assert called == [], "超出 mkline 窗口的日期不应触发 gtimg 前置源"
