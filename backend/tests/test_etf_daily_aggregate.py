"""ETF 当日日K 由分钟聚合落盘 (2026-10-23)。

背景: ETF 当日日K 原本**没有任何写入路径** ——
`quote_service.py` 的 `flush_live_daily_asset("etf", ...)` 是死代码:
`etf_records` 从 fuyao 快照里筛 ETF, 而 fuyao 快照只含股票 (与 ETF 维表交集恒 0),
所以 `_build_daily(etf_records)` 永远空, `kline_etf_daily` 当日分区始终缺失。

修法: `intraday_persist` 落盘 ETF 分钟后, 聚合当日 OHLCV 写 `kline_etf_daily`
(+ `kline_etf_enriched`, 因为读取端点扫的是 enriched 表), source=gtimg_agg。
次日 15:35 `daily_pipeline` 重拉一年窗口并以 keep="last" 覆盖为官方口径。
"""
from __future__ import annotations

from datetime import date

import polars as pl

from app.services import intraday_persist as ip


def _minute_df(symbols: list[str], day: str = "2026-10-23") -> pl.DataFrame:
    """构造分钟帧 (datetime 为字符串, 与 _fetch_gtimg_rows 契约一致)。"""
    rows = []
    for s in symbols:
        for i, (o, h, l, c, v) in enumerate([
            (1.00, 1.02, 0.99, 1.01, 100.0),
            (1.01, 1.05, 1.00, 1.04, 200.0),
            (1.04, 1.06, 1.03, 1.05, 300.0),
        ]):
            rows.append({
                "symbol": s, "datetime": f"{day} 09:{30 + i:02d}:00",
                "open": o, "high": h, "low": l, "close": c,
                "volume": v, "amount": v * c, "source": "gtimg",
            })
    return pl.DataFrame(rows)


def test_aggregate_produces_daily_ohlcv():
    """聚合: open=首根 open, high/low=极值, close=末根 close, volume/amount=求和。"""
    df = _minute_df(["510300.SH"]).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )
    out = ip._aggregate_minute_to_daily(df, date(2026, 10, 23))

    assert out.height == 1
    r = out.row(0, named=True)
    assert r["symbol"] == "510300.SH"
    assert r["date"] == date(2026, 10, 23)
    assert r["open"] == 1.00          # 首根 open
    assert r["close"] == 1.05         # 末根 close
    assert r["high"] == 1.06          # 极值
    assert r["low"] == 0.99
    assert r["volume"] == 600.0       # 100+200+300
    assert r["source"] == ip._SOURCE_GTIMG_AGG


def test_aggregate_output_columns_match_daily_schema():
    """输出必须含 source 列且列序稳定 (kline_etf_daily 现为 9 列)。"""
    df = _minute_df(["510300.SH"]).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )
    out = ip._aggregate_minute_to_daily(df, date(2026, 10, 23))
    assert out.columns == [
        "symbol", "date", "open", "high", "low", "close", "volume", "amount", "source",
    ]


def test_aggregate_orders_by_datetime_not_row_order():
    """open/close 必须按 datetime 取首末, 不能依赖输入行序 (并发拉取会乱序)。"""
    df = _minute_df(["510300.SH"]).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )
    shuffled = df.reverse()   # 故意倒序
    out = ip._aggregate_minute_to_daily(shuffled, date(2026, 10, 23))
    r = out.row(0, named=True)
    assert r["open"] == 1.00, "首根 open 应取 09:30 那根, 而非行序第一根"
    assert r["close"] == 1.05, "末根 close 应取 09:32 那根"


def test_aggregate_empty_returns_empty():
    assert ip._aggregate_minute_to_daily(pl.DataFrame(), date(2026, 10, 23)).is_empty()


def test_source_constant_is_traceable():
    """source 值用于区分聚合值与官方值, 改名会让历史排查失效。"""
    assert ip._SOURCE_GTIMG_AGG == "gtimg_agg"
