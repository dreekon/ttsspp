"""ETF 维表同步必须保留基金码段 (LOF/REIT)。

背景 (2026-10-24 事故): `sync_etf_instruments` 用上游
`exchanges.get_instruments(type=etf)` 整表覆写 `instruments_etf.parquet`。
上游只返回纯 ETF (1769 只), 不含 2026-10-23 手工并入的 383 只 LOF/REIT,
于是覆写后 LOF 从维表消失 → `resolve_asset_type` 判成 "stock" →
日K/分钟K 去查 kline_daily/kline_minute (LOF 不在其中) → 回退 LGDB
拿到 2~3 天前的陈旧数据, 而 kline_etf_daily 里数据完好。

本测试锁死修复后的契约: 无论上游返回什么, 基金码段标的都不能从维表消失。
"""
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import index_sync

# 基金码段样例: 160/161/501 是 LOF, 180/508 是 REIT, 506 是科创板基金
_FUND_SYMBOLS = ["160127.SZ", "161716.SZ", "501225.SH", "180101.SZ", "508000.SH", "506000.SH"]
# 上游真实会返回的纯 ETF
_ETF_SYMBOLS = ["510300.SH", "159915.SZ", "588000.SH"]


class _FakeRepo:
    """最小 repo 替身: 只实现 _preserve_fund_instruments 用到的三个成员。"""

    def __init__(self, tmp_path, existing: pl.DataFrame | None = None) -> None:
        self.tmp = tmp_path
        self.saved: list[pl.DataFrame] = []
        self.refreshed = 0
        self._existing = existing if existing is not None else pl.DataFrame()

    @property
    def store(self):
        return SimpleNamespace(data_dir=self.tmp)

    def get_etf_instruments(self):
        return self._existing

    def save_etf_instruments(self, df: pl.DataFrame) -> None:
        self.saved.append(df)

    def refresh_index_views(self) -> None:
        self.refreshed += 1


def _write_daily_partition(tmp_path, day: str, symbols: list[str]) -> None:
    """在 tmp 下造一个 kline_etf_daily 分区 (只写 symbol 列, 够扫描用)。"""
    d = tmp_path / "kline_etf_daily" / f"date={day}"
    d.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols}).write_parquet(d / "part.parquet")


def _upstream_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": _ETF_SYMBOLS,
        "name": ["沪深300ETF华泰柏瑞", "创业板ETF易方达", "科创50ETF华夏"],
        "code": [s.split(".")[0] for s in _ETF_SYMBOLS],
        "asset_type": ["etf"] * len(_ETF_SYMBOLS),
    })


@pytest.fixture
def no_lgdb(monkeypatch):
    """隔离 LGDB 网络: 名称一律取不到, 走 symbol 兜底 (验证不编造名称)。"""
    monkeypatch.setattr(index_sync, "_fetch_fund_names", lambda symbols: {})


@pytest.fixture(autouse=True)
def no_axdata(monkeypatch, request):
    """隔离 AxData 网络: 默认第三路来源为空。

    本机 AxData 常驻, 不隔离的话 `_fund_symbols_from_axdata()` 会真的返回 487 只,
    让这些用例的期望值随环境漂移。需要验证 AxData 来源的用例自己覆盖它。

    要测**真实**的 `_fund_symbols_from_axdata` 逻辑时, 用例声明 `real_axdata`
    fixture 即可跳过本隔离 (否则会把被测函数本身替换成 lambda)。
    """
    if "real_axdata" in request.fixturenames:
        return
    monkeypatch.setattr(index_sync, "_fund_symbols_from_axdata", lambda: {})


@pytest.fixture
def real_axdata():
    """声明本 fixture 即表示「不要隔离 `_fund_symbols_from_axdata`」。"""
    return None


def test_restores_fund_symbols_from_daily_partitions(tmp_path, no_lgdb):
    """维表被冲掉后, 从 kline_etf_daily 分区把基金码段找回来。"""
    _write_daily_partition(tmp_path, "2026-10-23", _ETF_SYMBOLS + _FUND_SYMBOLS)
    repo = _FakeRepo(tmp_path, existing=pl.DataFrame())  # 模拟「已被冲成只剩 ETF」

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())

    assert set(out["symbol"].to_list()) == set(_ETF_SYMBOLS) | set(_FUND_SYMBOLS)
    assert out.height == len(_ETF_SYMBOLS) + len(_FUND_SYMBOLS)
    # 基金码段的 asset_type 必须是 etf, 否则 resolve_asset_type 仍判 stock
    fund_rows = out.filter(pl.col("symbol").is_in(_FUND_SYMBOLS))
    assert set(fund_rows["asset_type"].to_list()) == {"etf"}
    # name 是必需列; LGDB 取不到时回退 symbol, 不能是 null
    assert fund_rows["name"].null_count() == 0


def test_keeps_names_from_existing_dim_table(tmp_path, monkeypatch):
    """现有维表里的中文名优先沿用, 不去 LGDB 重复拉。"""
    monkeypatch.setattr(
        index_sync, "_fetch_fund_names",
        lambda symbols: pytest.fail("现有维表已有名称, 不应再拉 LGDB"),
    )
    _write_daily_partition(tmp_path, "2026-10-23", _FUND_SYMBOLS)
    existing = pl.DataFrame({
        "symbol": _FUND_SYMBOLS,
        "name": ["南方消费LOF", "招商双债LOF", "全球芯片LOF", "博时蛇口产园REIT", "华安张江产业园REIT", "科创板基金"],
        "code": [s.split(".")[0] for s in _FUND_SYMBOLS],
        "asset_type": ["etf"] * len(_FUND_SYMBOLS),
    })
    repo = _FakeRepo(tmp_path, existing=existing)

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())

    names = dict(zip(out["symbol"].to_list(), out["name"].to_list(), strict=False))
    assert names["501225.SH"] == "全球芯片LOF"
    assert names["180101.SZ"] == "博时蛇口产园REIT"


def test_lgdb_names_used_when_missing(tmp_path, monkeypatch):
    """维表没有名称时从 LGDB 取; 取到的写进去, 取不到的回退 symbol。"""
    monkeypatch.setattr(
        index_sync, "_fetch_fund_names",
        lambda symbols: {s: f"名称-{s}" for s in symbols if s != "508000.SH"},
    )
    _write_daily_partition(tmp_path, "2026-10-23", _FUND_SYMBOLS)
    repo = _FakeRepo(tmp_path)

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())
    names = dict(zip(out["symbol"].to_list(), out["name"].to_list(), strict=False))

    assert names["501225.SH"] == "名称-501225.SH"
    assert names["508000.SH"] == "508000.SH"  # 取不到 → symbol 兜底, 不编造


def test_no_fund_symbols_is_noop(tmp_path, no_lgdb):
    """日K 分区和维表都没有基金码段时, 原样返回上游列表。"""
    _write_daily_partition(tmp_path, "2026-10-23", _ETF_SYMBOLS)
    repo = _FakeRepo(tmp_path)
    upstream = _upstream_df()

    out = index_sync._preserve_fund_instruments(repo, upstream)

    assert out.height == upstream.height
    assert set(out["symbol"].to_list()) == set(_ETF_SYMBOLS)


def test_sync_etf_instruments_preserves_fund(tmp_path, monkeypatch, no_lgdb):
    """端到端: sync_etf_instruments 落盘的维表里基金码段必须还在。"""
    _write_daily_partition(tmp_path, "2026-10-23", _ETF_SYMBOLS + _FUND_SYMBOLS)
    repo = _FakeRepo(tmp_path)
    monkeypatch.setattr(index_sync, "_fetch_instruments_by_type", lambda *a, **kw: _upstream_df())

    n = index_sync.sync_etf_instruments(repo)

    assert n == len(_ETF_SYMBOLS) + len(_FUND_SYMBOLS)
    assert repo.saved, "必须落盘一次"
    saved = repo.saved[-1]
    assert set(_FUND_SYMBOLS) <= set(saved["symbol"].to_list())
    assert repo.refreshed == 1


def test_empty_upstream_returns_unchanged(tmp_path):
    """上游返空时不做任何补全 (调用方会 return 0, 不落盘)。"""
    repo = _FakeRepo(tmp_path)
    out = index_sync._preserve_fund_instruments(repo, pl.DataFrame())
    assert out.is_empty()


# ---------------------------------------------------------------------------
# 第三路来源: AxData 维表
#
# 2026-11-10 实测: 164606.SZ / 164902.SZ 在 AxData 有正常成交, 但 TSP 维表
# 和 kline_etf_daily 都从未出现过 —— 前两路来源永远补不到它们, 形成自锁。
# ---------------------------------------------------------------------------


def test_restores_fund_symbols_from_axdata(tmp_path, no_lgdb, monkeypatch):
    """维表与日K分区都没有, 但 AxData 维表有时, 必须补回。"""
    monkeypatch.setattr(
        index_sync,
        "_fund_symbols_from_axdata",
        lambda: {"164606.SZ": "信用增利LOF", "164902.SZ": "交银添利LOF"},
    )
    _write_daily_partition(tmp_path, "2026-10-23", _ETF_SYMBOLS)
    repo = _FakeRepo(tmp_path, existing=pl.DataFrame())

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())

    assert set(out["symbol"].to_list()) == set(_ETF_SYMBOLS) | {"164606.SZ", "164902.SZ"}
    fund_rows = out.filter(pl.col("symbol").is_in(["164606.SZ", "164902.SZ"]))
    assert set(fund_rows["asset_type"].to_list()) == {"etf"}
    names = dict(zip(out["symbol"].to_list(), out["name"].to_list(), strict=False))
    assert names["164606.SZ"] == "信用增利LOF"
    assert names["164902.SZ"] == "交银添利LOF"


def test_axdata_names_skip_lgdb_lookup(tmp_path, monkeypatch):
    """AxData 已给名称时不再打 LGDB。"""
    monkeypatch.setattr(
        index_sync, "_fund_symbols_from_axdata", lambda: {"164606.SZ": "信用增利LOF"},
    )
    monkeypatch.setattr(
        index_sync, "_fetch_fund_names",
        lambda symbols: pytest.fail("AxData 已有名称, 不应再拉 LGDB"),
    )
    repo = _FakeRepo(tmp_path, existing=pl.DataFrame())

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())

    names = dict(zip(out["symbol"].to_list(), out["name"].to_list(), strict=False))
    assert names["164606.SZ"] == "信用增利LOF"


def test_existing_dim_name_wins_over_axdata(tmp_path, no_lgdb, monkeypatch):
    """名称优先级: 现有维表 > AxData (维表里是人工校对过的中文名)。"""
    monkeypatch.setattr(
        index_sync, "_fund_symbols_from_axdata", lambda: {"164606.SZ": "AxData名"},
    )
    existing = pl.DataFrame({
        "symbol": ["164606.SZ"],
        "name": ["信用增利LOF"],
        "code": ["164606"],
        "asset_type": ["etf"],
    })
    repo = _FakeRepo(tmp_path, existing=existing)

    out = index_sync._preserve_fund_instruments(repo, _upstream_df())

    names = dict(zip(out["symbol"].to_list(), out["name"].to_list(), strict=False))
    assert names["164606.SZ"] == "信用增利LOF"


def test_axdata_source_is_soft_failure(monkeypatch, real_axdata):
    """AxData 不可用时返回空 dict, 不抛异常 (不能阻断维表同步)。"""
    import app.plugins.axdata.client as axdata_client

    class _Boom:
        def __init__(self, *a, **kw):
            raise RuntimeError("AxData 挂了")

    monkeypatch.setattr(axdata_client, "build_client", _Boom)

    assert index_sync._fund_symbols_from_axdata() == {}


def test_axdata_source_filters_dead_and_unlisted(monkeypatch, real_axdata):
    """只收 listed + 有名称 + 基金码段; 排掉退市/停牌壳记录/纯 ETF。"""
    import app.plugins.axdata.client as axdata_client

    rows = [
        {"instrument_id": "164606.SZ", "asset_type": "fund", "listing_status": "listed", "name": "信用增利LOF"},
        {"instrument_id": "164902.SZ", "asset_type": "fund", "listing_status": "listed", "name": "交银添利LOF"},
        # 已退市
        {"instrument_id": "160137.SZ", "asset_type": "fund", "listing_status": "delisted", "name": "已退市LOF"},
        # listed 但无名称 (实测与「近3月无成交」完全重合)
        {"instrument_id": "160418.SZ", "asset_type": "fund", "listing_status": "listed", "name": None},
        # 非基金码段 (纯 ETF, 由上游列表负责)
        {"instrument_id": "510300.SH", "asset_type": "etf", "listing_status": "listed", "name": "沪深300ETF"},
        # 股票
        {"instrument_id": "000001.SZ", "asset_type": "stock", "listing_status": "listed", "name": "平安银行"},
    ]

    class _FakeClient:
        def query(self, table, *, fields, limit):
            assert table == "stock_basic_exchange"
            return rows, len(rows)

        def close(self):
            pass

    monkeypatch.setattr(axdata_client, "build_client", lambda **kw: _FakeClient())

    assert index_sync._fund_symbols_from_axdata() == {
        "164606.SZ": "信用增利LOF",
        "164902.SZ": "交银添利LOF",
    }
