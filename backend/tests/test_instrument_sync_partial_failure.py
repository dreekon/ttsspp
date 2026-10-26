"""标的维表同步: 单个交易所拉取失败时不能整表覆写。

背景 (2026-10-26 事故): `sync_instruments` 逐交易所拉 TickFlow
`exchanges.get_instruments(ex, type=stock)`, 任一所失败只记 WARNING,
随后仍用「成功所的行」整表覆写 `instruments.parquet`。

当天 SZ 返 `503 Service Unavailable`:
    instruments SH: 2468 stocks
    get_instruments(SZ) failed: 503 Service Unavailable
    instruments BJ: 353 stocks
    instruments synced: 2821 rows        ← 从 5889 掉到 2821

后果: 深市 3068 只全部从维表消失 → 前端列表里 `300584.SZ` / `301660.SZ` /
`002535.SZ` 等大批股票显示「—」无名称, 搜索也查不到 (search 端点走维表)。

本测试锁死修复后的契约: 失败交易所的标的必须从现有维表补回, 成功交易所
仍以本轮结果为准 (已退市标的正常消失)。
"""
from datetime import date

import polars as pl
import pytest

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


_SH_ITEMS = [_item("600000.SH", "浦发银行"), _item("688071.SH", "华依科技")]
_SZ_ITEMS = [_item("300584.SZ", "海辰药业"), _item("002535.SZ", "林州重机")]
_BJ_ITEMS = [_item("920000.BJ", "安徽凤凰")]


def _seed_table(data_dir, items: list[dict]) -> None:
    """把 items 写进现有维表 (模拟上次同步的完整结果)。"""
    rows = instrument_sync._flatten_instruments(items)
    df = pl.DataFrame(rows).with_columns(pl.lit(date(2026, 10, 24)).alias("as_of"))
    out = data_dir / "instruments" / "instruments.parquet"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(out)


@pytest.fixture
def patched(monkeypatch):
    """隔离 provider 路由 (强制走 tickflow 直连分支) 与股本补全副作用。"""
    monkeypatch.setattr(instrument_sync, "_fetch_instruments_via_provider", lambda: None)
    return monkeypatch


def _route(monkeypatch, per_exchange: dict) -> _FakeClient:
    client = _FakeClient(per_exchange)
    monkeypatch.setattr(instrument_sync, "get_client", lambda: client)
    return client


def test_failed_exchange_is_restored_from_existing(tmp_path, patched):
    """SZ 返 503 时, 深市标的必须从现有维表补回。"""
    _seed_table(tmp_path, _SH_ITEMS + _SZ_ITEMS + _BJ_ITEMS)
    _route(patched, {
        "SH": _SH_ITEMS,
        "SZ": RuntimeError("503 Service Unavailable"),
        "BJ": _BJ_ITEMS,
    })

    n = instrument_sync.sync_instruments(tmp_path)

    saved = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert n == saved.height
    symbols = set(saved["symbol"].to_list())
    # 深市必须还在
    assert {"300584.SZ", "002535.SZ"} <= symbols
    # 沪市/北交所也在
    assert {"600000.SH", "688071.SH", "920000.BJ"} <= symbols
    assert saved.height == 5


def test_empty_exchange_response_also_restores(tmp_path, patched):
    """返回空列表 (非抛异常) 同样视为失败, 不能把该所标的冲掉。"""
    _seed_table(tmp_path, _SH_ITEMS + _SZ_ITEMS)
    _route(patched, {"SH": _SH_ITEMS, "SZ": [], "BJ": []})

    instrument_sync.sync_instruments(tmp_path)

    symbols = set(pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")["symbol"].to_list())
    assert {"300584.SZ", "002535.SZ"} <= symbols


def test_successful_exchange_drops_delisted(tmp_path, patched):
    """成功交易所仍以本轮为准: 已退市标的正常消失, 不被历史维表强行保留。"""
    # 历史维表里有 600001 (已退市), 本轮 SH 只返 600000 + 688071
    _seed_table(tmp_path, _SH_ITEMS + [_item("600001.SH", "邯郸钢铁")])
    _route(patched, {"SH": _SH_ITEMS, "SZ": _SZ_ITEMS, "BJ": _BJ_ITEMS})

    instrument_sync.sync_instruments(tmp_path)

    symbols = set(pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")["symbol"].to_list())
    assert "600001.SH" not in symbols, "成功交易所的退市标的应正常消失"
    assert {"600000.SH", "688071.SH"} <= symbols


def test_all_exchanges_fail_keeps_existing(tmp_path, patched):
    """全部交易所失败 → 本轮 0 行 → 不落盘, 维表保持原样。"""
    _seed_table(tmp_path, _SH_ITEMS + _SZ_ITEMS + _BJ_ITEMS)
    before = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    _route(patched, {
        "SH": RuntimeError("503"), "SZ": RuntimeError("503"), "BJ": RuntimeError("503"),
    })

    n = instrument_sync.sync_instruments(tmp_path)

    assert n == 0
    after = pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")
    assert after.height == before.height


def test_no_existing_table_still_writes_partial(tmp_path, patched):
    """没有历史维表可补时, 仍写入成功的部分 (不能因为部分失败就什么都不做)。"""
    _route(patched, {"SH": _SH_ITEMS, "SZ": RuntimeError("503"), "BJ": _BJ_ITEMS})

    n = instrument_sync.sync_instruments(tmp_path)

    assert n == 3
    symbols = set(pl.read_parquet(tmp_path / "instruments" / "instruments.parquet")["symbol"].to_list())
    assert symbols == {"600000.SH", "688071.SH", "920000.BJ"}


def test_exchange_of_helper():
    """_exchange_of 从 symbol 后缀取交易所, 无法识别时返回空串。"""
    assert instrument_sync._exchange_of("300584.SZ") == "SZ"
    assert instrument_sync._exchange_of("600000.SH") == "SH"
    assert instrument_sync._exchange_of("920000.BJ") == "BJ"
    assert instrument_sync._exchange_of("300584.sz") == "SZ"
    assert instrument_sync._exchange_of("bad") == ""
