"""标的维表同步: 源端把「从未上市」的代码当股票返回时必须丢弃。

背景: TickFlow 的 `exchanges.get_instruments(ex, type=stock)` 会把 IPO 撤销 /
尚未上市的新股也列成 `type=cn_equity`。TSP 维表照收后 `derive_status` 把它们
判成 `listed` + `is_tradable=True`（`derive_status` 的设计意图是不静默降级，
让真实缺口暴露），于是它们进入了全量拉取的标的池、覆盖率分母和品种回归的
「前一交易日成分」。

这类代码的共同特征: **从未有过任何日K** —— 本地全部日K表 0 行、TickFlow 0 行、
axdata `stock_basic` 里根本不存在。2026-11-30 实测的 3 只是:

    002525.SZ 胜景山河  2012 年 IPO 被撤销
    300060.SZ 苏州恒久  2010 年 IPO 被撤销
    301661.SZ 猎奇智能  新股未上市, listing_date 为 1970-01-01 占位符

本测试锁死: 同步时一律丢弃, 且补回失败交易所的历史行时也不能把它们带回来。
判据不是「最近没数据」—— 正常停牌股不在清单里, 见 test_suspended_stock_kept。
"""
from datetime import date

import polars as pl

from app.services import instrument_sync


class _FakeExchanges:
    """按交易所返回预置标的; 值为 Exception 时模拟拉取失败。"""

    def __init__(self, per_exchange: dict) -> None:
        self.per_exchange = per_exchange
        self.calls: list[str] = []

    def get_instruments(self, ex: str, instrument_type: str = "stock"):
        self.calls.append(ex)
        val = self.per_exchange.get(ex)
        if isinstance(val, Exception):
            raise val
        return val


class _FakeClient:
    def __init__(self, per_exchange: dict) -> None:
        self.exchanges = _FakeExchanges(per_exchange)


def _item(symbol: str, name: str, **ext) -> dict:
    return {
        "symbol": symbol,
        "name": name,
        "code": symbol.split(".")[0],
        "exchange": symbol.rsplit(".", 1)[-1],
        "region": "CN",
        "type": "stock",
        "ext": {
            "listing_date": "2020-01-01",
            "total_shares": 1e8,
            "float_shares": 8e7,
            "tick_size": 0.01,
            "limit_up": 11.0,
            "limit_down": 9.0,
            **ext,
        },
    }


_NEVER_LISTED = [
    _item("002525.SZ", "胜景山河", listing_date=None),
    _item("300060.SZ", "苏州恒久", listing_date=None),
    _item("301661.SZ", "猎奇智能", listing_date="1970-01-01"),
]
_SH_ITEMS = [_item("600000.SH", "浦发银行")]
_SZ_ITEMS = [_item("300584.SZ", "海辰药业"), _item("002535.SZ", "林州重机")]
_BJ_ITEMS = [_item("920000.BJ", "安徽凤凰")]


def _seed_table(data_dir, items: list[dict]) -> None:
    """把 items 写进现有维表 (模拟上次同步的完整结果)。"""
    rows = instrument_sync._flatten_instruments(items)
    df = pl.DataFrame(rows).with_columns(pl.lit(date(2026, 10, 24)).alias("as_of"))
    out = data_dir / "instruments" / "instruments.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out)


def _patched(monkeypatch):
    monkeypatch.setattr(instrument_sync, "_fetch_instruments_via_provider", lambda: None)


def _route(monkeypatch, per_exchange: dict) -> _FakeClient:
    client = _FakeClient(per_exchange)
    monkeypatch.setattr(instrument_sync, "get_client", lambda: client)
    return client


def _saved(tmp_path) -> pl.DataFrame:
    return pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")


def test_never_listed_symbols_are_dropped_on_sync(tmp_path, monkeypatch):
    """源端返回的从未上市代码不能进维表。"""
    _patched(monkeypatch)
    _route(monkeypatch, {
        "SH": _SH_ITEMS,
        "SZ": _SZ_ITEMS + _NEVER_LISTED,
        "BJ": _BJ_ITEMS,
    })

    n = instrument_sync.sync_instruments(tmp_path)

    symbols = set(_saved(tmp_path)["symbol"].to_list())
    assert symbols == {"600000.SH", "300584.SZ", "002535.SZ", "920000.BJ"}
    assert n == 4
    for bad in ("002525.SZ", "300060.SZ", "301661.SZ"):
        assert bad not in symbols


def test_never_listed_not_restored_from_existing_table(tmp_path, monkeypatch):
    """SZ 拉取失败时从历史维表补回, 补回的旧行里也不能带这些代码。"""
    _patched(monkeypatch)
    # 历史维表里已经带着 3 只 (修复前的状态)
    _seed_table(tmp_path, _SH_ITEMS + _SZ_ITEMS + _BJ_ITEMS + _NEVER_LISTED)
    _route(monkeypatch, {
        "SH": _SH_ITEMS,
        "SZ": RuntimeError("503 Service Unavailable"),
        "BJ": _BJ_ITEMS,
    })

    instrument_sync.sync_instruments(tmp_path)

    symbols = set(_saved(tmp_path)["symbol"].to_list())
    # 失败交易所的正常标的照旧补回
    assert {"300584.SZ", "002535.SZ"} <= symbols
    for bad in ("002525.SZ", "300060.SZ", "301661.SZ"):
        assert bad not in symbols, f"{bad} 不应从旧维表补回"


def test_suspended_stock_is_kept(tmp_path, monkeypatch):
    """判据是「从未有过日K」, 不是「最近没数据」: 正常停牌股必须留下。"""
    _patched(monkeypatch)
    suspended = _item("000001.SZ", "平安银行", listing_date="1991-04-03")
    _route(monkeypatch, {"SH": _SH_ITEMS, "SZ": [suspended], "BJ": _BJ_ITEMS})

    instrument_sync.sync_instruments(tmp_path)

    assert "000001.SZ" in set(_saved(tmp_path)["symbol"].to_list())


def test_drop_helper_logs_and_counts(caplog):
    """_drop_never_listed 直接调用时: 丢弃 + warning, 正常行原样保留。"""
    rows = instrument_sync._flatten_instruments(_NEVER_LISTED + _SZ_ITEMS)
    with caplog.at_level("WARNING"):
        kept = instrument_sync._drop_never_listed(rows)

    assert [r["symbol"] for r in kept] == ["300584.SZ", "002535.SZ"]
    assert "从未上市" in caplog.text


def test_drop_helper_tolerates_empty():
    """空输入原样返回, 不抛错。"""
    assert instrument_sync._drop_never_listed([]) == []
