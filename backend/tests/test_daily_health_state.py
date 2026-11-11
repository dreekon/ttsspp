"""日K完整性状态文件的读取契约。

2026-11-06 事故：`scan_recent_integrity()` 新增 `symbol_regression` 种类后，
`daily_health._read()` 仍按旧白名单校验 kind → 整份状态被判「无法读取」，
boot 自检的自动修补直接抛 `DailyIntegrityError`，检测到了却修不了。
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.market_time import cn_today
from app.services import daily_health
from app.services.data_integrity import AUTO_REPAIR_MAX_LAG_DAYS, IntegrityIssue


def _write(root, entries):
    path = daily_health._path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "entries": entries, "revisions": {}}), encoding="utf-8"
    )


def _entry(**overrides):
    base = {
        "asset_type": "etf",
        "day": "2026-11-05",
        "symbol": "510300.SH",
        "needs_raw": True,
        "needs_enriched": True,
        "kind": "symbol_regression",
        "reason": "较前一交易日少 91 只品种（容差 3）",
    }
    base.update(overrides)
    return base


def test_symbol_regression_kind_is_readable(tmp_path):
    """新增 kind 不得让整份状态不可读 —— 否则自动修补永远起不来。"""
    _write(tmp_path, [_entry()])

    entries = daily_health.snapshot(tmp_path)["entries"]
    assert entries[0]["kind"] == "symbol_regression"


def test_legacy_kinds_still_readable(tmp_path):
    _write(tmp_path, [_entry(kind=k) for k in ("missing", "snapshot", "corrupt", "invalid")])
    assert len(daily_health.snapshot(tmp_path)["entries"]) == 4


def test_structural_corruption_still_raises(tmp_path):
    """放宽 kind 白名单不等于放弃校验：类型错/缺字段仍必须报错。"""
    _write(tmp_path, [_entry(kind=7)])
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.snapshot(tmp_path)

    _write(tmp_path, [{k: v for k, v in _entry().items() if k != "reason"}])
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.snapshot(tmp_path)


def test_symbol_regression_does_not_block_other_symbols(tmp_path):
    """已登记的少品种不得锁死整个资产。

    2026-11-06：指数 11-04 少 31 只（provider_unsupported）被记成 pending 后，
    `assert_usable(root, "stock")` 直接抛错 —— 指数是股票的依赖，等于全站回测
    与选股停摆。现在只有命中 `known-gaps.yaml` accepted 的少品种才不阻断。
    """
    _write(tmp_path, [_entry(asset_type="index", symbol="000013.SH")])
    daily_health.assert_usable(tmp_path, "stock")
    daily_health.assert_usable(tmp_path, "index")


def test_unregistered_symbol_regression_still_blocks(tmp_path):
    """未登记的少品种仍然要红：不能因为接入了 known-gaps 就把新事故放过。"""
    recent = (cn_today() - timedelta(days=1)).isoformat()
    _write(tmp_path, [_entry(asset_type="stock", symbol="600000.SH", day=recent)])
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.assert_usable(tmp_path, "stock")


def test_stale_symbol_regression_is_report_only(tmp_path):
    """超出自动修复窗口的少品种只报告：历史覆盖观测不能永久锁死计算。"""
    old = (cn_today() - timedelta(days=AUTO_REPAIR_MAX_LAG_DAYS + 1)).isoformat()
    _write(tmp_path, [_entry(asset_type="stock", symbol="600000.SH", day=old)])
    daily_health.assert_usable(tmp_path, "stock")


def test_record_scan_persists_only_in_window_symbol_regression(tmp_path):
    """30 天自检不得把窗口外的历史少品种重新写回状态。"""
    today = date(2026, 11, 6)
    stale_day = today - timedelta(days=AUTO_REPAIR_MAX_LAG_DAYS + 10)
    recent_day = today - timedelta(days=1)
    issues = [
        IntegrityIssue(stale_day, "kline_daily", "symbol_regression", symbols=("600001.SH",)),
        IntegrityIssue(recent_day, "kline_daily", "symbol_regression", symbols=("600002.SH",)),
    ]
    daily_health.record_scan(
        tmp_path, issues, assets=["stock"], start=stale_day, end=today, today=today,
    )

    entries = daily_health.snapshot(tmp_path)["entries"]
    assert [entry["day"] for entry in entries] == [recent_day.isoformat()]


def test_real_raw_issue_still_blocks(tmp_path):
    """不能因为放宽 symbol_regression 就连 snapshot/missing 也放过。"""
    _write(tmp_path, [_entry(kind="snapshot")])
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.assert_usable(tmp_path, "etf")


def test_state_entries_on_closed_days_are_dropped(tmp_path, monkeypatch):
    """日历确认休市日的存量 missing 必须自愈, 否则修补队列永远修不完。

    2026-05-04/05 劳动节的股票/ETF missing 来自「指数表有港股指数分区」的
    误判; 数据源不可能返回这两天, 只能靠日历判定丢弃。
    """
    import polars as pl

    import app.data_providers
    from app.services import data_integrity as di

    fake = SimpleNamespace(is_custom_provider=lambda name: False)
    monkeypatch.setattr(app.data_providers, "custom", fake)
    di._CAL = (0.0, None)
    calendar_dir = tmp_path / "trading_calendar"
    calendar_dir.mkdir()
    pl.DataFrame({
        "date": [date(2026, 4, 30), date(2026, 5, 6)],
        "is_open": [True, True],
    }).write_parquet(calendar_dir / "all.parquet")

    _write(tmp_path, [
        _entry(asset_type="stock", symbol=None, day="2026-05-04", kind="missing"),
        _entry(asset_type="stock", symbol=None, day="2026-05-06", kind="missing"),
    ])

    daily_health.record_scan(
        tmp_path, [], assets=["stock"], start=date(2026, 5, 1), end=date(2026, 5, 7),
        today=date(2026, 11, 10),
    )
    assert [e["day"] for e in daily_health.snapshot(tmp_path)["entries"]] == ["2026-05-06"]
