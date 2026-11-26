"""known-gaps 匹配与 accepted 判定。"""
from __future__ import annotations

import json
from datetime import date, timedelta

import polars as pl
import pytest

from app.market_time import cn_today
from app.services import daily_health, data_integrity, integrity_check, known_gaps

DAY = date(2026, 10, 30)


def _gap(**overrides) -> dict:
    base = {
        "id": "test-gap",
        "table": "kline_etf_daily",
        "kind": "symbol_regression",
        "since": "2026-10-30",
        "status": "accepted",
    }
    base.update(overrides)
    return base


def test_matching_requires_table_kind_date_and_accepted_status():
    gap = _gap()
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "symbol_regression", gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_daily", date(2026, 10, 30), "symbol_regression", gaps=[gap],
    ) is None
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "snapshot", gaps=[gap],
    ) is None
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 29), "symbol_regression", gaps=[gap],
    ) is None
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "symbol_regression",
        gaps=[{**gap, "status": "open"}],
    ) is None


def test_symbols_must_all_match():
    gap = _gap(symbols=["160001.SZ", "160002.SZ"])
    assert known_gaps.matching_gap(
        "kline_etf_daily", DAY, "symbol_regression",
        ("160001.SZ", "160002.SZ"), gaps=[gap],
    ) == gap
    # 多品种 issue 只要有一只未登记就不接受，避免用旧缺口掩盖新增品种。
    assert known_gaps.matching_gap(
        "kline_etf_daily", DAY, "symbol_regression",
        ("160001.SZ", "160003.SZ"), gaps=[gap],
    ) is None


def test_open_ended_gap_no_longer_covers_future_days():
    """只写 since 的登记只覆盖当天，不再无限期向后覆盖。

    2026-11-10 的整日断更就是被 `etf-lof-sparse-2026-10-30`（只写 since）
    降级成「已接受」的：一条为 10-30 那几只低流动性 LOF 写的登记，12 天后
    自动成了 11-10 的通行证。
    """
    gap = _gap(since="2026-10-30")  # 无 until、无 review_by
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "symbol_regression", gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 31), "symbol_regression", gaps=[gap],
    ) is None
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 11, 10), "symbol_regression", gaps=[gap],
    ) is None


def test_review_by_bounds_a_structural_gap():
    """结构性缺口用 review_by 表达「到期必须复审」，而不是无限期。"""
    gap = _gap(since="2026-10-30", review_by="2026-12-11")
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 11, 10), "symbol_regression", gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 12, 11), "symbol_regression", gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 12, 12), "symbol_regression", gaps=[gap],
    ) is None


def test_gap_without_kind_does_not_apply():
    """缺 kind 的登记不再等于「匹配该表所有问题类型」。"""
    gap = _gap()
    gap.pop("kind")
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "symbol_regression", gaps=[gap],
    ) is None
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "snapshot", gaps=[gap],
    ) is None


def test_until_is_inclusive():
    gap = _gap(until="2026-10-30")
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 30), "symbol_regression", gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_etf_daily", date(2026, 10, 31), "symbol_regression", gaps=[gap],
    ) is None


def test_symbol_prefixes_and_empty_symbol_issue():
    gap = _gap(symbol_prefixes=["160", "161"])
    assert known_gaps.matching_gap(
        "kline_etf_daily", DAY, "symbol_regression",
        ("160001.SZ", "161002.SZ"), gaps=[gap],
    ) == gap
    assert known_gaps.matching_gap(
        "kline_etf_daily", DAY, "symbol_regression", ("162001.SZ",), gaps=[gap],
    ) is None
    # 无法定位品种的 issue 不能被“限定品种”的缺口吞掉。
    assert known_gaps.matching_gap(
        "kline_etf_daily", DAY, "missing", (), gaps=[gap],
    ) is None


def _write_daily(root, day: date, symbols: list[str]) -> None:
    part = root / "kline_daily" / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": symbols,
        "date": [day] * len(symbols),
        "open": [10.0] * len(symbols),
        "high": [10.1] * len(symbols),
        "low": [9.9] * len(symbols),
        "close": [10.0] * len(symbols),
        "volume": [100.0] * len(symbols),
        "amount": [1000.0] * len(symbols),
    }).write_parquet(part / "part.parquet")


def _prepare_regression(tmp_path, monkeypatch, *, end: date | None = None):
    end = end or cn_today() - timedelta(days=1)
    days = [end - timedelta(days=2), end - timedelta(days=1), end]
    monkeypatch.setattr(data_integrity, "_trading_calendar", lambda: set(days))
    all_symbols = [f"60000{i}.SH" for i in range(10)]
    _write_daily(tmp_path, days[0], all_symbols)
    _write_daily(tmp_path, days[1], all_symbols)
    _write_daily(tmp_path, days[2], all_symbols[:5])
    return tmp_path / "known-gaps.yaml", end


def _write_gap(path, *, prefixes: str = "60000") -> None:
    """写一条「结构性缺口」登记：since + review_by（覆盖到复审日）。

    必须带 review_by/until —— 只写 since 的登记现在只覆盖 since 当天
    （见 known_gaps.gap_effective_until 与 2026-11-10 的事故说明）。
    """
    path.write_text(
        "version: 1\ngaps:\n"
        "  - id: test-gap\n"
        "    table: kline_daily\n"
        "    kind: symbol_regression\n"
        "    since: '2026-10-28'\n"
        "    review_by: '2026-12-31'\n"
        "    status: accepted\n"
        f"    symbol_prefixes: ['{prefixes}']\n",
        encoding="utf-8",
    )


def test_accepted_issue_is_not_repairable_or_persisted(tmp_path, monkeypatch):
    gap_path, end = _prepare_regression(tmp_path, monkeypatch)
    _write_gap(gap_path)
    monkeypatch.setattr(known_gaps, "DEFAULT_PATH", gap_path)

    report = integrity_check.run_check(
        tmp_path, lookback_days=3, asset_types=["stock"], end_date=end,
    )

    assert report["status"] == "accepted"
    assert report["accepted_count"] == 1
    assert report["repairable_count"] == 0
    row = next(r for r in report["issues"] if r["kind"] == "symbol_regression")
    assert row["accepted"] is True and row["known_gap"] == "test-gap"
    assert row["repairable"] is False
    daily_health.assert_usable(tmp_path, "stock")
    assert daily_health.snapshot(tmp_path)["entries"] == []


def test_unregistered_issue_still_blocks_and_is_repairable(tmp_path, monkeypatch):
    gap_path, end = _prepare_regression(tmp_path, monkeypatch)
    _write_gap(gap_path, prefixes="999")
    monkeypatch.setattr(known_gaps, "DEFAULT_PATH", gap_path)

    report = integrity_check.run_check(
        tmp_path, lookback_days=3, asset_types=["stock"], end_date=end,
    )

    assert report["status"] == "issues"
    assert report["accepted_count"] == 0
    assert report["repairable_count"] == 1
    assert report["issues"][0]["accepted"] is False
    with pytest.raises(daily_health.DailyIntegrityError):
        daily_health.assert_usable(tmp_path, "stock")


def test_stale_unregistered_issue_is_report_only(tmp_path, monkeypatch):
    """超出自动修复窗口的少品种只报告: 不持久化、不阻断、不进修补队列。"""
    gap_path, end = _prepare_regression(
        tmp_path, monkeypatch, end=cn_today() - timedelta(days=10),
    )
    _write_gap(gap_path, prefixes="999")
    monkeypatch.setattr(known_gaps, "DEFAULT_PATH", gap_path)

    report = integrity_check.run_check(
        tmp_path, lookback_days=30, asset_types=["stock"], end_date=end,
    )

    row = next(r for r in report["issues"] if r["kind"] == "symbol_regression")
    assert row["accepted"] is False
    assert row["repairable"] is False
    assert row["report_only"] is True
    assert report["repairable_count"] == 0
    assert report["report_only_count"] == 1
    assert report["status"] == "observed"
    daily_health.assert_usable(tmp_path, "stock")
    assert daily_health.snapshot(tmp_path)["entries"] == []


def _write_state(root, entries: list[dict]) -> None:
    path = daily_health._path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "entries": entries, "revisions": {}}), encoding="utf-8",
    )


def test_prune_drops_accepted_and_stale_symbol_regression(tmp_path, monkeypatch):
    gap_path = tmp_path / "known-gaps.yaml"
    monkeypatch.setattr(known_gaps, "DEFAULT_PATH", gap_path)
    # 直接写状态, 验证清理逻辑本身; 扫描侧的窗口过滤由 record_scan 的用例覆盖。
    _write_state(tmp_path, [
        {"asset_type": "stock", "day": "2026-10-28", "symbol": "600001.SH",
         "needs_raw": True, "needs_enriched": True, "kind": "symbol_regression",
         "reason": "test"},
        {"asset_type": "stock", "day": "2026-10-20", "symbol": "600002.SH",
         "needs_raw": True, "needs_enriched": True, "kind": "symbol_regression",
         "reason": "test"},
        {"asset_type": "stock", "day": "2026-10-27", "symbol": "600003.SH",
         "needs_raw": True, "needs_enriched": True, "kind": "symbol_regression",
         "reason": "test"},
        {"asset_type": "stock", "day": "2026-10-27", "symbol": None,
         "needs_raw": True, "needs_enriched": True, "kind": "corrupt",
         "reason": "test"},
    ])
    assert len(daily_health.snapshot(tmp_path)["entries"]) == 4

    _write_gap(gap_path, prefixes="600001")
    dry = daily_health.prune_stale_state(
        tmp_path, today=date(2026, 10, 28), stale_days=7, dry_run=True,
    )
    assert dry["accepted"] == 1 and dry["stale"] == 1
    assert dry["after"] == 2
    assert len(daily_health.snapshot(tmp_path)["entries"]) == 4

    applied = daily_health.prune_stale_state(
        tmp_path, today=date(2026, 10, 28), stale_days=7,
    )
    assert applied["after"] == 2
    assert "backup" in applied
    remaining = daily_health.snapshot(tmp_path)["entries"]
    assert {entry["symbol"] for entry in remaining} == {"600003.SH", None}


def test_index_bond_volume_null_gap_matches_399413():
    """399413.SZ 债券指数 volume 恒 null (axdata 未标 bond), 由登记接受。"""
    day = date(2026, 11, 20)
    gap = known_gaps.matching_gap(
        "kline_index_daily", day, "invalid", ("399413.SZ",),
    )
    assert gap is not None
    assert gap["id"] == "index-bond-volume-null-2026-11-26"
    assert gap["kind"] == "invalid"
    assert gap["status"] == "accepted"
    assert gap["review_by"] == "2026-12-31"
    assert "399413.SZ" in gap["symbols"]

    # 区间内逐日命中 (含端点 since)
    for offset in range(5):
        assert known_gaps.matching_gap(
            "kline_index_daily", date(2026, 11, 20) + timedelta(days=offset),
            "invalid", ("399413.SZ",),
        ) is not None

    # 其它指数不被这条登记掩盖
    assert known_gaps.matching_gap(
        "kline_index_daily", day, "invalid", ("000001.SH",),
    ) is None
