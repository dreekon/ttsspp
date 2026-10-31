"""L-02 A7 分钟-K 路由与迁移锁死 (本轮最关键的闸门)。

背景: NAS 缺陷 —— ``kline_sync.sync_and_persist_minute`` 的 ``asset_type`` 路由
未贯穿到全部子路径, ETF 分钟数据可能被写进 ``kline_minute`` (股票目录), 或
清理/迁移按股票视图误删 ETF 文件。本文件把 stock/ETF 的落盘目录、视图刷新、
最新/最早时间查询、symbol→date 迁移、null-datetime 清理全部按 asset_type 锁死。

参考实现: ``app/services/kline_sync.py`` 的
  ``_latest_minute_datetime`` / ``_earliest_minute_datetime`` /
  ``_cleanup_null_datetime_minute`` / ``_migrate_symbol_to_date_partition`` /
  ``sync_and_persist_minute``。

mock 范式沿用 ``tests/test_minute_routing.py`` (monkeypatch 模块属性 + 自定义源),
不依赖任何真实行情源。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from threading import Lock
from unittest.mock import MagicMock

import polars as pl

from app.services import kline_sync

# ----------------------------------------------------------------------------
# 辅助: 构造分钟帧 + 自定义源 mock + 端到端跑 sync_and_persist_minute
# ----------------------------------------------------------------------------


def _minute_df(symbol: str = "600519.SH") -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": [symbol],
        "datetime": [datetime(2026, 1, 15, 9, 35, 0)],
        "open": [100.0], "high": [101.0], "low": [99.5], "close": [100.5],
        "volume": [1000.0], "amount": [100500.0],
    })


def _setup_custom_minute(monkeypatch, provider: object) -> None:
    """统一 mock 自定义分钟源路由: preferences + provider_has_dataset + get_provider。

    2026-10-23 上游 v0.3.13 (#494) 改了 provider 解析: `_resolve_minute_provider`
    不再用 `provider_has_dataset()`，改为直读 `provider.config.datasets` 并 fail-closed
    (自定义源缺 minute dataset 时报错而非静默回退 TickFlow)。故 mock provider 必须
    提供 `config.datasets`，否则被判定为「未配置 minute 数据」而 written=0。
    """
    monkeypatch.setattr(kline_sync.preferences, "get_minute_data_provider", lambda: "mock_src")
    monkeypatch.setattr("app.data_providers.custom.provider_has_dataset", lambda name, ds: True)
    monkeypatch.setattr("app.data_providers.custom.get_provider", lambda name: provider)
    provider.config.datasets = {"daily", "minute", "full_minute"}


def _run_sync(monkeypatch, data_dir: Path, asset_type: str, df: pl.DataFrame):
    """真实跑一次 sync_and_persist_minute, 返回 (written, db_execute_mock)。

    走真实的分区落盘 (``_write_minute_partition``) 与真实的 stock/ETF 目录解析,
    只把"取数"换成自定义源 mock。内部依赖最小 mock, 不触碰 app/ 源码。
    """
    provider = MagicMock()
    provider.get_minute.return_value = df
    _setup_custom_minute(monkeypatch, provider)

    # 只 mock "何时拉取" / "批次额度" / "分段长度"; 目录与落盘逻辑全真。
    monkeypatch.setattr(kline_sync, "_latest_minute_datetime", lambda repo, asset_type="stock": None)
    monkeypatch.setattr(kline_sync, "resolve_limit", lambda *a, **kw: MagicMock(batch=100, rpm=30))
    monkeypatch.setattr(kline_sync.preferences, "get_minute_sync_segment_days", lambda: 20)

    repo = MagicMock()
    repo.store.data_dir = data_dir
    repo._write_lock = Lock()
    # v0.3.23 起运行期视图刷新统一走 repo.refresh_view (持 _ddl_lock, 修并发
    # Catalog write-write conflict), 不再直连 db.execute。测试改为捕获 refresh_view
    # 的 (name, glob) 实参 —— 断言语义不变: 表名必须按 asset_type 选。
    refreshed: list[tuple[str, str]] = []
    repo.refresh_view = lambda name, glob: refreshed.append((name, glob)) or True
    db_execute = MagicMock()
    repo.db.execute = db_execute

    written = kline_sync.sync_and_persist_minute(
        [df["symbol"][0]], repo, MagicMock(), asset_type=asset_type,
    )
    return written, refreshed


# ----------------------------------------------------------------------------
# 1) ETF 分钟数据落独立目录, 不污染股票目录
# ----------------------------------------------------------------------------


def test_sync_and_persist_minute_etf_writes_etf_dir(monkeypatch, tmp_path: Path) -> None:
    written, _ = _run_sync(monkeypatch, tmp_path, "etf", _minute_df("510300.SH"))

    assert written > 0, "ETF 分钟帧未写入 (written == 0)"
    etf_parts = list((tmp_path / "kline_etf_minute").glob("date=*"))
    assert etf_parts, "ETF 分钟数据未落到 kline_etf_minute"
    assert any(d.glob("*.parquet") for d in etf_parts), "kline_etf_minute 分区无 parquet"
    assert not (tmp_path / "kline_minute").exists(), "ETF 分钟数据误落 kline_minute (NAS 缺陷复现)"


# ----------------------------------------------------------------------------
# 2) 股票分钟数据落 kline_minute (反向断言)
# ----------------------------------------------------------------------------


def test_sync_and_persist_minute_stock_writes_kline_minute(monkeypatch, tmp_path: Path) -> None:
    written, _ = _run_sync(monkeypatch, tmp_path, "stock", _minute_df("600519.SH"))

    assert written > 0
    stock_parts = list((tmp_path / "kline_minute").glob("date=*"))
    assert stock_parts, "股票分钟数据未落到 kline_minute"
    assert not (tmp_path / "kline_etf_minute").exists(), "股票分钟数据误落 kline_etf_minute"


# ----------------------------------------------------------------------------
# 3) 视图刷新按 asset_type 选视图
# ----------------------------------------------------------------------------


def test_etf_refreshes_etf_view(monkeypatch, tmp_path: Path) -> None:
    _, refreshed = _run_sync(monkeypatch, tmp_path, "etf", _minute_df("510300.SH"))

    names = [n for n, _g in refreshed]
    assert "kline_etf_minute" in names, (
        f"未刷新 kline_etf_minute 视图; 实际刷新: {refreshed}"
    )
    # glob 必须指向 ETF 目录, 不能是股票目录
    etf_glob = dict(refreshed).get("kline_etf_minute", "")
    assert "/kline_etf_minute/" in etf_glob, f"ETF 视图 glob 指向错误: {etf_glob}"


def test_stock_refreshes_kline_minute_view(monkeypatch, tmp_path: Path) -> None:
    _, refreshed = _run_sync(monkeypatch, tmp_path, "stock", _minute_df("600519.SH"))

    names = [n for n, _g in refreshed]
    assert "kline_minute" in names, f"未刷新 kline_minute 视图; 实际刷新: {refreshed}"
    assert "kline_etf_minute" not in names, "股票轮误刷 ETF 视图"


# ----------------------------------------------------------------------------
# 4) 最新 / 最早时间查询命中 ETF 视图
# ----------------------------------------------------------------------------


def test_latest_and_earliest_minute_datetime_use_etf_view() -> None:
    captured: list[str] = []

    def _execute_one(sql, params=None):
        captured.append(sql)
        return (datetime(2026, 1, 15, 9, 35, 0),)

    repo = MagicMock()
    repo.execute_one = _execute_one

    latest = kline_sync._latest_minute_datetime(repo, asset_type="etf")
    earliest = kline_sync._earliest_minute_datetime(repo, asset_type="etf")

    assert latest is not None and earliest is not None
    assert len(captured) == 2
    assert all("kline_etf_minute" in s for s in captured), (
        f"ETF 查询未命中 kline_etf_minute: {captured}"
    )
    assert all("kline_minute" not in s for s in captured), (
        f"ETF 查询误命中股票视图: {captured}"
    )


# ----------------------------------------------------------------------------
# 5) symbol→date 迁移按 asset_type 选目录 (冻结契约 #4)
# ----------------------------------------------------------------------------


def test_migrate_symbol_to_date_partition_respects_asset_type(tmp_path: Path) -> None:
    """asset_type='etf' 时迁移目标必须是 ``kline_etf_minute``, 而非 kline_minute。"""
    etf_dir = tmp_path / "kline_etf_minute"
    old_sym_dir = etf_dir / "symbol=510300.SH"
    old_sym_dir.mkdir(parents=True)
    _minute_df("510300.SH").write_parquet(old_sym_dir / "part.parquet")

    # kline_minute 故意不存在: 若实现仍读股票目录会直接 return, 什么也不迁移。
    assert not (tmp_path / "kline_minute").exists()

    repo = MagicMock()
    repo.store.data_dir = tmp_path

    kline_sync._migrate_symbol_to_date_partition(repo, asset_type="etf")

    date_dirs = sorted(p.name for p in etf_dir.glob("date=*"))
    assert date_dirs == ["date=2026-01-15"], "ETF 旧 symbol= 分区未迁成 date= 分区"
    assert not old_sym_dir.exists(), "旧 symbol= 目录未清理"


# ----------------------------------------------------------------------------
# 6) null-datetime 清理按 asset_type 选视图 (冻结契约 #5)
# ----------------------------------------------------------------------------


def test_cleanup_null_datetime_minute_targets_etf_view(tmp_path: Path) -> None:
    """asset_type='etf' 时清理查询必须命中 ``kline_etf_minute`` (否则按股票视图状态误删 ETF)。"""
    part = tmp_path / "kline_etf_minute" / "date=2026-01-15" / "part.parquet"
    part.parent.mkdir(parents=True)
    _minute_df("510300.SH").write_parquet(part)

    captured: list[str] = []

    def _execute_one(sql, params=None):
        captured.append(sql)
        return (10, 0)  # total=10, non_null=0 → 触发清理

    repo = MagicMock()
    repo.store.data_dir = tmp_path
    repo.execute_one = _execute_one

    kline_sync._cleanup_null_datetime_minute(repo, asset_type="etf")

    assert captured, "未执行清理探测查询"
    assert any("kline_etf_minute" in s for s in captured), (
        f"ETF 清理查询未命中 kline_etf_minute: {captured}"
    )
    assert not part.exists(), "全 null datetime 的 ETF parquet 未被清理"
