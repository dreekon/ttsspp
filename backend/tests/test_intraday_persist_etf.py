"""ETF/LOF 分钟K 分表落盘测试 (2026-10-23 新增)。

上游原生起分钟K 按资产分表 (kline_minute / kline_etf_minute; v0.1.60 引入),
读取端点 /api/kline/minute 用 resolve_asset_type() 分流。若 ETF 分钟写进
kline_minute, 读侧按 asset_type="etf" 查 kline_etf_minute 就是空 —— 静默不可见。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import polars as pl
import pytest

from app.services import intraday_persist as ip
from app.services import preferences as prefs


@pytest.fixture(autouse=True)
def _legacy_gtimg_source(monkeypatch):
    """默认取数源已是 axdata; 历史用例都按 gtimg 语义写, 这里固定回 gtimg。

    axdata 相关用例在用例体内再次 monkeypatch 覆盖本 fixture。
    """
    monkeypatch.setattr(prefs, "get_intraday_minute_source", lambda: "gtimg")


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


def _axdata_rows(symbols: list[str], day: str = "2026-10-23") -> dict[str, list[dict]]:
    """模拟 `_fetch_axdata_rows` 的返回契约 (datetime 已转字符串, source=axdata)。"""
    out: dict[str, list[dict]] = {}
    for s in symbols:
        frame = _minute_df([s], day).with_columns(pl.lit("axdata").alias("source"))
        out[s] = frame.rows(named=True)
    return out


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


# ── 取数源切换 (2026-11-10): axdata minute_live 为主源, gtimg 补缺 ──────────


def test_axdata_is_primary_source(tmp_path, monkeypatch):
    """默认源 axdata: 全市场命中时不得调用 gtimg, source 列标 axdata。"""
    repo = _FakeRepo(tmp_path, etf_symbols=["510300.SH"], stock_symbols=["600519.SH"])
    monkeypatch.setattr(prefs, "get_intraday_minute_source", lambda: "axdata")
    monkeypatch.setattr(
        ip, "_fetch_axdata_rows",
        lambda syms, day: (_axdata_rows(syms, day.isoformat()), []),
    )

    def fail_gtimg(syms):
        raise AssertionError("axdata 已全覆盖, 不应回落 gtimg")

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", fail_gtimg)
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS([]))
    assert r["ok"] is True
    assert r["fetch_source"] == "axdata"
    assert r["source_stat"]["axdata"] == 1
    assert r["source_stat"]["etf:axdata"] == 1
    assert r["fetch_stat"]["股票:axdata:symbols"] == 1
    assert r["fetch_stat"]["ETF:axdata:symbols"] == 1
    # 落盘行的 source 必须随行写入, 供事后区分口径
    stock_df = pl.read_parquet(
        tmp_path / "kline_minute_live" / "date=2026-10-23" / "part.parquet"
    )
    assert set(stock_df["source"].to_list()) == {"axdata"}


def test_axdata_missing_symbols_fall_back_to_gtimg(tmp_path, monkeypatch):
    """axdata 未覆盖的代码只回落 gtimg 补缺, 已覆盖的不得重复拉。"""
    repo = _FakeRepo(
        tmp_path, etf_symbols=[], stock_symbols=["600519.SH", "000001.SZ"],
    )
    monkeypatch.setattr(prefs, "get_intraday_minute_source", lambda: "axdata")
    monkeypatch.setattr(
        ip, "_fetch_axdata_rows",
        lambda syms, day: (_axdata_rows(["600519.SH"], day.isoformat()), ["000001.SZ"]),
    )
    gt_calls: list[list[str]] = []

    def fake_gtimg(syms):
        gt_calls.append(list(syms))
        return {s: _minute_df([s]).rows(named=True) for s in syms}, []

    monkeypatch.setattr(ip, "_fetch_gtimg_rows", fake_gtimg)
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS([]))
    assert r["ok"] is True
    assert gt_calls == [["000001.SZ"]], "只应补拉 axdata 缺失的标的"
    assert r["source_stat"]["axdata"] == 1
    assert r["source_stat"]["gtimg"] == 1


def test_axdata_unavailable_falls_back_to_gtimg(tmp_path, monkeypatch):
    """axdata 整体异常 → 整轮回落 gtimg, 不能因单源故障丢当日数据。"""
    repo = _FakeRepo(tmp_path, etf_symbols=[], stock_symbols=["600519.SH"])
    monkeypatch.setattr(prefs, "get_intraday_minute_source", lambda: "axdata")

    def boom(syms, day):
        raise RuntimeError("axdata down")

    monkeypatch.setattr(ip, "_fetch_axdata_rows", boom)
    monkeypatch.setattr(
        ip, "_fetch_gtimg_rows",
        lambda syms: ({s: _minute_df([s]).rows(named=True) for s in syms}, []),
    )
    monkeypatch.setattr(ip, "cn_today", lambda: datetime(2026, 10, 23).date())
    monkeypatch.setattr(ip, "in_continuous_session", lambda: True)

    r = ip.persist_buffer_snapshot(repo, _FakeQS([]))
    assert r["ok"] is True
    assert r["source_stat"]["gtimg"] == 1


def test_fetch_axdata_rows_reads_minute_live_with_explicit_limit(monkeypatch):
    """`_fetch_axdata_rows`: 读 minute_live、显式传行数上限、按块查询、归一 920xxx。"""
    from datetime import date

    calls: list[dict] = []
    rows = [
        {
            "ts_code": "920305.SH",  # 源端把北交所标成 .SH, mapping 应纠正为 .BJ
            "trade_date": "20261110",
            "minute_time": "09:30:00",
            "open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05,
            "vol": 100.0, "amount": 105.0, "vol_unit": "lot",
        }
    ]

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        def query(self, table, *, fields, filters=None, start_date=None,
                  end_date=None, limit="unset"):
            calls.append(dict(
                table=table, fields=fields, filters=filters,
                start_date=start_date, end_date=end_date, limit=limit,
            ))
            return rows, len(rows)

        def close(self):
            pass

    monkeypatch.setattr("app.plugins.axdata.client.AxDataClient", FakeClient)
    monkeypatch.setattr(ip, "_AXDATA_CHUNK", 2)

    ok, missing = ip._fetch_axdata_rows(
        ["920305.BJ", "600519.SH", "000001.SZ"], date(2026, 11, 10),
    )

    assert len(calls) == 2, "3 只 / 每块 2 只 → 2 块"
    assert all(c["table"] == "minute_live" for c in calls)
    # 必须显式传 limit: 省略字段会吃源端默认 1000 行 (静默截断)
    assert all(c["limit"] == ip._AXDATA_LIMIT for c in calls)
    assert ip._AXDATA_CHUNK * 242 < ip._AXDATA_LIMIT, "块大小 × 242 根必须留出余量"
    assert all(c["start_date"] == c["end_date"] == "20261110" for c in calls)
    assert {"ts_code": ["920305.BJ", "600519.SH"]} in [c["filters"] for c in calls]
    assert ok["920305.BJ"][0]["symbol"] == "920305.BJ"
    assert ok["920305.BJ"][0]["volume"] == 100.0
    assert sorted(missing) == ["000001.SZ", "600519.SH"]


def test_fetch_axdata_rows_truncated_block_falls_back(monkeypatch):
    """返回行数触顶 → 该块整体回落 gtimg, 不得用半份数据落盘。"""
    from datetime import date

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        def query(self, table, *, fields, filters=None, start_date=None,
                  end_date=None, limit=None):
            # 模拟被截断: count 正好等于上限
            return [], limit

        def close(self):
            pass

    monkeypatch.setattr("app.plugins.axdata.client.AxDataClient", FakeClient)
    ok, missing = ip._fetch_axdata_rows(["600519.SH"], date(2026, 11, 10))
    assert ok == {}
    assert missing == ["600519.SH"]
