"""AxData `daily` → ext 写入方契约测试（纯逻辑，无网络）。

钉住三件会静默出错的事：
1. 代码/日期归一只做一次去重键映射，结果仍与逐行一致；
2. `volume_hand` 与 LGDB 路径同口径（`vol` 已是手，round 到整数）；
3. ETF 的 `pb` 保持 `0.0` 占位，不因 AxData 给 null 而改变分区语义。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl

from app.services import axdata_daily_ext as ext


class _FakeClient:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.closed = False
        self.calls: list[dict] = []

    def query_paged(self, table, *, fields, filters=None, start_date=None, end_date=None, page_limit=100_000):
        self.calls.append({"table": table, "fields": list(fields), "start": start_date, "end": end_date})
        yield self._rows

    def close(self) -> None:
        self.closed = True


def _row(**overrides) -> dict:
    base = {
        "ts_code": "000001.SZ",
        "trade_date": "20261110",
        "close": 11.86,
        "vol": 748890.4,
        "source": "tencent+fuyao",
        "pre_close": 11.89,
        "ref_close": 11.8897,
        "turnover": 0.39,
        "pct_chg": -0.25,
        "amplitude": 1.26,
        "is_st": False,
        "vol_ratio": 0.49,
        "total_share": 19405918198.0,
        "float_share": 19405684991.0,
        "total_mv": 230154000000.0,
        "float_mv": 230151000000.0,
        "pe_ttm": 5.293335,
        "pb": 0.48,
    }
    base.update(overrides)
    return base


def _data_dir(tmp_path: Path) -> Path:
    (tmp_path / "instruments").mkdir()
    (tmp_path / "instruments_etf").mkdir()
    pl.DataFrame({"symbol": ["000001.SZ"]}).write_parquet(
        tmp_path / "instruments" / "instruments.parquet"
    )
    pl.DataFrame({"symbol": ["510050.SH"]}).write_parquet(
        tmp_path / "instruments_etf" / "instruments_etf.parquet"
    )
    return tmp_path


def test_rows_to_ext_matches_lgdb_shape():
    frame = ext.rows_to_ext([_row()])

    assert frame.height == 1
    assert frame.schema == pl.Schema(ext.SCHEMA)
    row = frame.row(0, named=True)
    assert row["symbol"] == "000001.SZ"
    assert row["date"] == date(2026, 11, 10)
    assert row["volume_hand"] == 748890.0
    assert row["total_share"] == 19405918198
    assert row["source"] == "axdata:tencent+fuyao"


def test_rows_to_ext_drops_rows_without_code_or_date():
    frame = ext.rows_to_ext([_row(), _row(ts_code=None), _row(trade_date="bad")])
    assert frame.height == 1


def test_rows_to_ext_drops_valuation_only_rows():
    """AxData `daily` 会混入只有 fuyao 估值、没有 OHLCV 的行。

    2026-11-10 实测 7 只 (000831.SZ 等)。它们不在 `kline_daily` 里，写进 ext
    会让两表键不再重合，必须丢弃。
    """
    frame = ext.rows_to_ext([
        _row(),
        _row(ts_code="000831.SZ", close=None, vol=None, pre_close=None, pct_chg=None, pb=None),
    ])
    assert frame["symbol"].to_list() == ["000001.SZ"]


def test_rows_to_ext_empty_returns_contract_schema():
    frame = ext.rows_to_ext([])
    assert frame.height == 0
    assert frame.schema == pl.Schema(ext.SCHEMA)


def test_export_day_splits_stock_and_etf(tmp_path):
    data_dir = _data_dir(tmp_path)
    client = _FakeClient([_row(), _row(ts_code="510050.SH", pb=None, pe_ttm=None)])

    written = ext.export_day(date(2026, 11, 10), data_dir=data_dir, client=client)

    assert written == {"stock": 1, "etf": 1}
    assert client.closed is False, "外部传入的 client 不应被关闭"
    assert client.calls[0]["start"] == "20261110"

    stock = pl.read_parquet(data_dir / "kline_daily_ext" / "date=2026-11-10" / "part.parquet")
    etf = pl.read_parquet(data_dir / "kline_etf_daily_ext" / "date=2026-11-10" / "part.parquet")
    assert stock["symbol"].to_list() == ["000001.SZ"]
    assert etf["symbol"].to_list() == ["510050.SH"]
    assert etf["pb"].to_list() == [0.0], "ETF 无估值必须保持 0.0 占位"


def test_export_day_is_idempotent(tmp_path):
    data_dir = _data_dir(tmp_path)
    rows = [_row()]

    ext.export_day(date(2026, 11, 10), data_dir=data_dir, client=_FakeClient(rows))
    ext.export_day(date(2026, 11, 10), data_dir=data_dir, client=_FakeClient(rows))

    stock = pl.read_parquet(data_dir / "kline_daily_ext" / "date=2026-11-10" / "part.parquet")
    assert stock.height == 1


def test_export_day_empty_source_writes_nothing(tmp_path):
    data_dir = _data_dir(tmp_path)
    written = ext.export_day(date(2026, 11, 10), data_dir=data_dir, client=_FakeClient([]))

    assert written == {"stock": 0, "etf": 0}
    assert not (data_dir / "kline_daily_ext").exists()


def test_export_day_refuses_when_both_dimensions_missing(tmp_path):
    """维表全空时必须拒绝写入。

    `classify()` 对两张维表都没有的标的兜底返回 "etf"。若不加守卫，维表缺失
    （每日同步偶发失败）会把整市场股票写进 `kline_etf_daily_ext`，分区看起来
    完全正常 —— 只能靠这条测试拦住。
    """
    (tmp_path / "instruments").mkdir()
    (tmp_path / "instruments_etf").mkdir()
    written = ext.export_day(
        date(2026, 11, 10),
        data_dir=tmp_path,
        client=_FakeClient([_row(), _row(ts_code="510050.SH")]),
    )

    assert written == {"stock": 0, "etf": 0}
    assert not (tmp_path / "kline_daily_ext").exists()
    assert not (tmp_path / "kline_etf_daily_ext").exists()
