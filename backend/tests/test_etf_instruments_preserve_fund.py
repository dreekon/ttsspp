"""ETF 维表同步必须保留基金码段 (LOF/REIT)。

背景 (2026-10-24 事故): `sync_etf_instruments` 用上游
`exchanges.get_instruments(type=etf)` 整表覆写 `instruments_etf.parquet`。
上游只返回纯 ETF (1769 只), 不含 2026-10-23 手工并入的 383 只 LOF/REIT,
于是覆写后 LOF 从维表消失 → `resolve_asset_type` 判成 "stock" →
日K/分钟K 去查 kline_daily/kline_minute (LOF 不在其中) → 回退 LGDB
拿到 2~3 天前的陈旧数据, 而 kline_etf_daily 里数据完好。

本测试锁死修复后的契约: 无论上游返回什么, 基金码段标的都不能从维表消失。
"""
import polars as pl
import pytest
from types import SimpleNamespace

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

    names = dict(zip(out["symbol"].to_list(), out["name"].to_list()))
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
    names = dict(zip(out["symbol"].to_list(), out["name"].to_list()))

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
