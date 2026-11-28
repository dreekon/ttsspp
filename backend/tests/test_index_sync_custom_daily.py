"""指数/ETF 日K同步的自定义数据源路由 (#502)。

修复前 sync_and_persist_index_daily / sync_and_persist_etf_daily 经
kline_sync.sync_daily_batch 硬编码走 TickFlow, 无视日K数据源偏好;
修复后与个股 sync_and_persist_daily_batch 同一路由语义:
声明了 daily 数据集的自定义源接管 (asset_type=index/etf), 空手而归回退 TickFlow。
"""
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import index_sync, kline_sync, preferences


class _Caps:
    """TickFlow 能力集替身: has() 恒返回配置值。"""

    def __init__(self, ok: bool) -> None:
        self.ok = ok

    def has(self, cap) -> bool:
        return self.ok


class _FakeProvider:
    """自定义源替身: iter_daily 记录入参并产出预置帧; frames 为空模拟「仅服务股票」。"""

    def __init__(self, frames: list[pl.DataFrame] | None = None, use_get_daily: bool = False) -> None:
        self.frames = frames or []
        self.use_get_daily = use_get_daily
        self.iter_calls: list[dict] = []

    def iter_daily(self, symbols, start_time=None, end_time=None, asset_type="stock", on_chunk_done=None):
        self.iter_calls.append({
            "symbols": list(symbols), "asset_type": asset_type,
            "start_time": start_time, "end_time": end_time,
        })
        yield from self.frames

    def get_daily(self, symbols, start_time=None, end_time=None, asset_type="stock", on_chunk_done=None):
        self.iter_calls.append({
            "symbols": list(symbols), "asset_type": asset_type,
            "start_time": start_time, "end_time": end_time,
        })
        return pl.concat(self.frames, how="diagonal_relaxed") if self.frames else pl.DataFrame()


class _FakeRepo:
    def __init__(self, tmp_path) -> None:
        self.tmp = tmp_path
        self.index_rows: list[pl.DataFrame] = []
        self.index_enriched: list[pl.DataFrame] = []
        self.etf_rows: list[pl.DataFrame] = []
        self.etf_enriched: list[pl.DataFrame] = []
        self.refreshed = 0

    @property
    def store(self):
        return SimpleNamespace(data_dir=self.tmp)

    def get_index_instruments(self):
        return pl.DataFrame({"symbol": ["000001.SH", "399001.SZ"]})

    def get_etf_instruments(self):
        return pl.DataFrame({"symbol": ["510300.SH"]})

    def append_index_daily(self, df, **kwargs):
        self.index_rows.append(df)

    def append_index_enriched(self, df, **kwargs):
        self.index_enriched.append(df)

    def append_etf_daily(self, df, **kwargs):
        self.etf_rows.append(df)

    def append_etf_enriched(self, df, **kwargs):
        self.etf_enriched.append(df)

    def refresh_index_views(self):
        self.refreshed += 1


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """路由到 fake_src 并隔离 TickFlow 路径副作用; 返回可配置的测试上下文。"""
    monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "fake_src")
    # TickFlow 路径副作用隔离: 限速/批量计算与网络调用全部替身化
    tickflow_calls: list[list[str]] = []

    def _fake_sync_daily_batch(symbols, **kwargs):
        tickflow_calls.append(list(symbols))
        return pl.DataFrame()

    monkeypatch.setattr(kline_sync, "sync_daily_batch", _fake_sync_daily_batch)
    monkeypatch.setattr(
        index_sync, "compute_enriched",
        lambda df, factors=None, instruments=None, asset_type="stock": df,
    )
    monkeypatch.setattr(index_sync, "resolve_limit", lambda capset, cap, **kw: SimpleNamespace(batch=100, rpm=600))
    monkeypatch.setattr(index_sync, "min_batch", lambda size, limit: 50)
    monkeypatch.setattr(index_sync, "sleep_between_batches", lambda i, rpm: None)
    return SimpleNamespace(tmp_path=tmp_path, monkeypatch=monkeypatch, tickflow_calls=tickflow_calls)


def _route(harness, provider):
    from app.data_providers import custom as custom_sources

    harness.monkeypatch.setattr(custom_sources, "provider_has_dataset", lambda name, ds: name == "fake_src" and ds == "daily")
    harness.monkeypatch.setattr(custom_sources, "get_provider", lambda name: provider)


def _index_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["000001.SH", "399001.SZ"],
        "date": ["2026-10-20", "2026-10-20"],
        "close": [3813.79, 13118.62],
    })


def _etf_df() -> pl.DataFrame:
    return pl.DataFrame({"symbol": ["510300.SH"], "date": ["2026-10-20"], "close": [4.236]})


# ---------------------------------------------------------------- 指数日K
def test_custom_provider_takes_over_index_daily(harness):
    provider = _FakeProvider(frames=[_index_df()])
    _route(harness, provider)
    repo = _FakeRepo(harness.tmp_path)

    # TickFlow 无 KLINE_DAILY_BATCH 能力 (纯自定义源部署) 也要能同步成功
    rows = index_sync.sync_and_persist_index_daily(repo, _Caps(ok=False))

    assert rows == 2
    assert provider.iter_calls[0]["asset_type"] == "index"
    assert provider.iter_calls[0]["symbols"] == ["000001.SH", "399001.SZ"]
    assert repo.index_rows and repo.index_rows[0].height == 2
    assert repo.index_enriched and repo.index_enriched[0].height == 2
    assert repo.refreshed == 1
    assert harness.tickflow_calls == []  # 不再走 TickFlow


def test_custom_index_daily_via_get_daily_only_provider(harness):
    """仅实现 get_daily (无 iter_daily) 的源: 包装为单帧, 同样接管。"""
    provider = _FakeProvider(frames=[_index_df()], use_get_daily=True)
    _route(harness, provider)
    provider.iter_daily = None  # 摘掉 iter_daily, 强制走 get_daily 分支
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, _Caps(ok=True))

    assert rows == 2
    assert provider.iter_calls[0]["asset_type"] == "index"
    assert harness.tickflow_calls == []


def test_custom_provider_stock_only_falls_back_to_tickflow(harness):
    """源对 asset_type=index 空手而归 (fuyao/tdxquant/amber 均如此) → 回退 TickFlow。"""
    provider = _FakeProvider(frames=[])
    _route(harness, provider)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, _Caps(ok=True))

    assert rows == 0
    assert repo.index_rows == []
    assert len(harness.tickflow_calls) >= 1  # 回退到 TickFlow 路径
    assert repo.refreshed == 1


def test_provider_without_daily_dataset_falls_back(harness):
    from app.data_providers import custom as custom_sources

    harness.monkeypatch.setattr(custom_sources, "provider_has_dataset", lambda name, ds: False)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, _Caps(ok=True))

    assert rows == 0
    assert len(harness.tickflow_calls) >= 1


def test_tickflow_provider_keeps_original_path(harness):
    harness.monkeypatch.setattr(preferences, "get_daily_data_provider", lambda: "tickflow")
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_index_daily(repo, _Caps(ok=True))

    assert rows == 0
    assert len(harness.tickflow_calls) >= 1
    assert repo.index_rows == []


# ---------------------------------------------------------------- ETF 日K
def test_custom_provider_takes_over_etf_daily(harness):
    provider = _FakeProvider(frames=[_etf_df()])
    _route(harness, provider)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, _Caps(ok=False))

    assert rows == 1
    assert provider.iter_calls[0]["asset_type"] == "etf"
    assert repo.etf_rows and repo.etf_rows[0].height == 1
    assert repo.etf_enriched and repo.etf_enriched[0].height == 1
    assert harness.tickflow_calls == []


def test_custom_etf_stock_only_falls_back_to_tickflow(harness):
    provider = _FakeProvider(frames=[])
    _route(harness, provider)
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, _Caps(ok=True))

    assert rows == 0
    assert len(harness.tickflow_calls) >= 1


# ---------------------------------------------------------------- ETF 落盘品种白名单
def test_etf_persist_drops_non_etf_symbols(harness, caplog):
    """源端帧里混进非维表品种时必须挡在 ETF 表外。

    2026-11-19/20 事故：000002.SZ（万科A，股票）被原样写进 kline_etf_daily，
    抬高前一交易日成分数，让 11-23 的品种回归多算一只。回补脚本一直有
    load_universe 白名单，主同步路径没有 —— 这条钉住主路径的口子。
    """
    polluted = pl.DataFrame({
        "symbol": ["510300.SH", "000002.SZ"],
        "date": ["2026-11-20", "2026-11-20"],
        "close": [4.236, 7.77],
    })
    _route(harness, _FakeProvider(frames=[polluted]))
    repo = _FakeRepo(harness.tmp_path)

    rows = index_sync.sync_and_persist_etf_daily(repo, _Caps(ok=False))

    assert repo.etf_rows, "合法 ETF 仍应落盘"
    persisted = set(repo.etf_rows[0]["symbol"].to_list())
    assert persisted == {"510300.SH"}, "股票代码不得进入 kline_etf_daily"
    assert rows == 1, "返回行数应为过滤后的行数"
    assert "非 ETF 维表品种" in caplog.text


def test_etf_persist_keeps_pure_etf_frame_untouched(harness):
    """白名单不得误伤合法帧（含 LOF/REIT 等维表内品种）。"""
    pure = pl.DataFrame({
        "symbol": ["510300.SH", "166105.SZ"],
        "date": ["2026-11-20", "2026-11-20"],
        "close": [4.236, 1.011],
    })
    _route(harness, _FakeProvider(frames=[pure]))
    repo = _FakeRepo(harness.tmp_path)
    repo.get_etf_instruments = lambda: pl.DataFrame(
        {"symbol": ["510300.SH", "166105.SZ"]}
    )

    rows = index_sync.sync_and_persist_etf_daily(repo, _Caps(ok=False))

    assert rows == 2
    assert set(repo.etf_rows[0]["symbol"].to_list()) == {"510300.SH", "166105.SZ"}


# ---------------------------------------------------------------- 维表 asset_type 落值
def _instr_frame(symbols, asset_type="index"):
    return pl.DataFrame({
        "symbol": list(symbols),
        "name": list(symbols),
        "code": [s.split(".")[0] for s in symbols],
        "asset_type": [asset_type] * len(symbols),
    })


class _InstrRepo:
    """捕获 save_index_instruments / save_etf_instruments 入参的仓库替身。"""

    def __init__(self, tmp_path) -> None:
        self.tmp = tmp_path
        self.saved_index: list[pl.DataFrame] = []
        self.saved_etf: list[pl.DataFrame] = []
        self.refreshed = 0

    @property
    def store(self):
        return SimpleNamespace(data_dir=self.tmp)

    def save_index_instruments(self, df):
        self.saved_index.append(df)

    def save_etf_instruments(self, df):
        self.saved_etf.append(df)

    def get_etf_instruments(self):
        return pl.DataFrame({"symbol": [], "name": []})

    def refresh_index_views(self):
        self.refreshed += 1


def _isolate_sync(monkeypatch, frames):
    """免费通道返回预置帧；付费补充返回 index 帧；状态/基金补回全部隔离。"""
    done: set[str] = set()

    def _fetch(instrument_type, label):
        if instrument_type not in frames or instrument_type in done:
            return pl.DataFrame()
        done.add(instrument_type)
        return frames[instrument_type]

    monkeypatch.setattr(index_sync, "_fetch_instruments_by_type", _fetch)
    monkeypatch.setattr(index_sync, "apply_instrument_status", lambda data_dir, family, frame, **kw: frame)
    monkeypatch.setattr(index_sync, "_preserve_fund_instruments", lambda repo, df: df)
    monkeypatch.setattr(index_sync, "_fund_symbols_from_axdata", lambda: {})
    monkeypatch.setattr(index_sync, "_fund_symbols_from_repo", lambda repo: set())


def test_sync_index_instruments_maps_bond_and_equity_from_both_sources(harness, monkeypatch):
    from app.services import index_class

    monkeypatch.setattr(index_class, "bond_symbols", lambda *, force=False: frozenset({"000012.SH"}))
    frames = {
        "index": _instr_frame(["000012.SH", "000001.SH"]),
        "etf": _instr_frame(["510300.SH"], asset_type="etf"),
    }
    _isolate_sync(harness.monkeypatch, frames)

    # 付费补充: 再加一只债券指数 (待由 bond 名单统一覆盖)
    class _Caps2:
        def has(self, cap):
            return True

    class _Quotes:
        def get_by_universes(self, **kwargs):
            return [{"symbol": "399001.SZ"}]

    monkeypatch.setattr(index_sync, "get_client", lambda: SimpleNamespace(quotes=_Quotes()))
    from app.tickflow import policy
    monkeypatch.setattr(policy, "detect_capabilities", lambda force=False: _Caps2())
    monkeypatch.setattr(
        index_sync, "_quotes_to_index_instruments",
        lambda resp: _instr_frame([q["symbol"] for q in resp]),
    )

    repo = _InstrRepo(harness.tmp_path)
    total = index_sync.sync_index_instruments(repo)

    assert total == 4  # 3 指数 (2 免费 + 1 付费补充) + 1 ETF
    saved = repo.saved_index[0]
    mapping = dict(zip(saved["symbol"].to_list(), saved["asset_type"].to_list(), strict=True))
    assert mapping == {
        "000012.SH": "bond",
        "000001.SH": "equity",
        "399001.SZ": "equity",
    }
    assert "index" not in saved["asset_type"].to_list()
    # ETF 分支不变
    assert repo.saved_etf[0]["asset_type"].unique().to_list() == ["etf"]


def test_sync_index_instruments_soft_failure_makes_all_equity(harness, monkeypatch):
    from app.plugins.axdata import client as axdata_client
    from app.services import index_class

    def _boom(*, for_probe=False):
        raise RuntimeError("axdata down")

    index_class.invalidate_cache()
    monkeypatch.setattr(axdata_client, "build_client", _boom)
    frames = {"index": _instr_frame(["000012.SH", "000001.SH"])}
    _isolate_sync(harness.monkeypatch, frames)
    from app.tickflow import policy
    monkeypatch.setattr(policy, "detect_capabilities", lambda force=False: None)

    repo = _InstrRepo(harness.tmp_path)
    try:
        index_sync.sync_index_instruments(repo)
    finally:
        index_class.invalidate_cache()

    saved = repo.saved_index[0]
    assert saved["asset_type"].unique().to_list() == ["equity"]
