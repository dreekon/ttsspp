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
    def __init__(self, tmp: Path, etf_symbols: list[str], stock_symbols: list[str] | None = None):
        self.store = type("S", (), {"data_dir": tmp})()
        self._etf = pl.DataFrame({"symbol": etf_symbols})
        # 2026-10-26: 股票池改为取 instruments 维表 (不再依赖 intraday_buffer)
        self._stock = pl.DataFrame(
            {"symbol": stock_symbols if stock_symbols is not None else ["600519.SH"]}
        )

    def get_etf_instruments(self) -> pl.DataFrame:
        return self._etf

    def get_instruments(self) -> pl.DataFrame:
        return self._stock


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

    etf_dir = tmp_path / "kline_etf_minute_live" / "date=2026-10-23" / "part.parquet"
    assert etf_dir.exists(), "ETF 分钟未写入 kline_etf_minute_live"
    etf_df = pl.read_parquet(etf_dir)
    assert sorted(etf_df["symbol"].to_list()) == sorted(etf)

    stock_dir = tmp_path / "kline_minute_live" / "date=2026-10-23" / "part.parquet"
    stock_df = pl.read_parquet(stock_dir)
    assert "510300.SH" not in stock_df["symbol"].to_list(), "ETF 泄漏进股票表"
    assert not (tmp_path / "kline_minute" / "date=2026-10-23" / "part.parquet").exists(), (
        "盘中分钟K 不得写 canonical"
    )


def test_buffer_etf_member_is_reclassified(tmp_path, monkeypatch):
    """维表若混入 ETF (instruments 与 instruments_etf 重叠), 应从股票池剔除并计数。

    2026-10-26 后股票池改取 instruments 维表, 故这里把重叠标的放进 `stock_symbols`
    而非 buffer —— 防重逻辑本身不变, 只是输入来源变了。
    """
    etf = ["510300.SH"]
    # instruments 维表里错误地含了一只 ETF
    repo = _FakeRepo(tmp_path, etf, stock_symbols=["600519.SH", "510300.SH"])

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", lambda syms: ({}, list(syms)))
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS(["600519.SH", "510300.SH"]))
    assert r["reclassified"] == 1
    assert r["symbols"]["stock"] == 1


def test_stock_pool_does_not_depend_on_realtime_buffer(tmp_path, monkeypatch):
    """实时行情关闭 (buffer 为空) 时, 股票分钟K 仍必须落盘。

    2026-10-26 事故: 原股票池取 `buffer._bars`, 实时行情一关池子就空, 股票段
    整段被跳过 (当天 ETF 更新到 13:54, 股票停在 11:30)。gtimg 取数与实时行情
    无关, 池子必须来自维表。
    """
    repo = _FakeRepo(tmp_path, etf_symbols=["510300.SH"],
                     stock_symbols=["600519.SH", "000001.SZ"])

    fetched: list[list[str]] = []

    def fake_fetch(symbols):
        fetched.append(list(symbols))
        return {s: _minute_df([s]).rows(named=True) for s in symbols}, []

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", fake_fetch)
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    # buffer 为空 = 实时行情关闭
    r = ip.persist_buffer_snapshot(repo, _FakeQS([]))

    assert r["ok"] is True
    assert r["symbols"]["stock"] == 2, "实时关闭时股票池仍应为维表全量"
    stock_dir = tmp_path / "kline_minute_live" / "date=2026-10-23" / "part.parquet"
    assert stock_dir.exists(), "实时关闭时股票分钟K 未落盘"
    assert sorted(pl.read_parquet(stock_dir)["symbol"].to_list()) == ["000001.SZ", "600519.SH"]


def test_empty_buffer_skips_fallback_without_error(tmp_path, monkeypatch):
    """实时关闭时 buffer.dump_all() 为空: gtimg 全失败 → 本轮无数据 (ok=False 但无异常),
    兜底段不得因空 buffer 报错或产生 intraday_buffer 行。"""
    repo = _FakeRepo(tmp_path, etf_symbols=[], stock_symbols=["600519.SH"])

    # gtimg 全部失败 → 唯一可能的来源是兜底, 但 buffer 空
    monkeypatch.setattr(ip, "_fetch_gtimg_rows", lambda syms: ({}, list(syms)))
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS([]))
    assert r["ok"] is False
    assert r["skipped_reason"] == "no_data"
    assert "source_stat" not in r, "空 buffer 不应产生任何兜底行"
