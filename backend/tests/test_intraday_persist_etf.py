"""ETF/LOF 分钟K 分表落盘测试 (2026-10-23 新增)。

上游 v0.3.12 起分钟K 按资产分表 (kline_minute / kline_etf_minute),
读取端点 /api/kline/minute 用 resolve_asset_type() 分流。若 ETF 分钟写进
kline_minute, 读侧按 asset_type="etf" 查 kline_etf_minute 就是空 —— 静默不可见。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl

from app.services import intraday_persist as ip


def _minute_df(symbols: list[str], day: str = "2026-10-23") -> pl.DataFrame:
    rows = []
    for s in symbols:
        rows.append({
            "symbol": s,
            "datetime": f"{day} 09:30:00",
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05,
            "volume": 100.0, "amount": 105.0, "source": "gtimg",
        })
    # 不转 datetime: _persist_schema_frame 会自己转, 桩须保持上游字符串契约
    return pl.DataFrame(rows)


class _FakeRepo:
    def __init__(self, tmp: Path, etf_symbols: list[str]):
        self.store = type("S", (), {"data_dir": tmp})()
        self._etf = pl.DataFrame({"symbol": etf_symbols})

    def get_etf_instruments(self) -> pl.DataFrame:
        return self._etf


class _FakeBuffer:
    def __init__(self, symbols: list[str]):
        self._bars = {s: None for s in symbols}

    def dump_all(self) -> pl.DataFrame:
        return pl.DataFrame()


class _FakeQS:
    def __init__(self, symbols: list[str]):
        self.intraday_buffer = _FakeBuffer(symbols)


def test_etf_written_to_etf_table_not_stock(tmp_path, monkeypatch):
    """ETF 必须写 kline_etf_minute, 不能写进 kline_minute。"""
    stock = ["600519.SH"]
    etf = ["510300.SH", "159915.SZ"]
    repo = _FakeRepo(tmp_path, etf)

    def fake_fetch(symbols):
        # 与真实 _fetch_gtimg_rows 契约一致: 行内 datetime 是 "YYYY-MM-DD HH:MM:SS" 字符串
        return {s: _minute_df([s]).rows(named=True) for s in symbols}, []

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", fake_fetch)
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS(stock))
    assert r["ok"] is True
    assert r["symbols"]["etf"] == 2

    etf_dir = tmp_path / "kline_etf_minute" / "date=2026-10-23" / "part.parquet"
    assert etf_dir.exists(), "ETF 分钟未写入 kline_etf_minute"
    etf_df = pl.read_parquet(etf_dir)
    assert sorted(etf_df["symbol"].to_list()) == sorted(etf)

    stock_dir = tmp_path / "kline_minute" / "date=2026-10-23" / "part.parquet"
    stock_df = pl.read_parquet(stock_dir)
    assert "510300.SH" not in stock_df["symbol"].to_list(), "ETF 泄漏进股票表"


def test_buffer_etf_member_is_reclassified(tmp_path, monkeypatch):
    """buffer 若混入 ETF, 应从股票池剔除并计数, 避免写错表。"""
    etf = ["510300.SH"]
    repo = _FakeRepo(tmp_path, etf)

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", lambda syms: ({}, list(syms)))
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS(["600519.SH", "510300.SH"]))
    assert r["reclassified"] == 1
    assert r["symbols"]["stock"] == 1
