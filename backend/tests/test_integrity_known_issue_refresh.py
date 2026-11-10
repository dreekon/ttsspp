"""日K修补不得把「少品种」降级成「仅需重算」（2026-11-10）。

`run_repair` 开头会按当前文件重判已登记异常，把已经修好的降级为
`kind="recompute"`。但 `symbol_regression` 是「相对前一交易日」的跨日比较，
`inspect_daily_partition` 只看单个分区必然判它没问题；一旦被降级，
`plan_daily_repair` 直接跳过 recompute，整个修补一步取数都没做，重算完指标
再自检，同一个少品种照样报「修补后仍有 N 个问题」。
现场：2026-11-09 ETF 少 102 只，作业 307693ca14 在 8 秒内「修完」并失败。
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import polars as pl

from app.market_time import cn_today
from app.services import integrity_check as ic

STATE = "user_data/daily_integrity_state.json"
DAY = cn_today() - timedelta(days=1)


def _write_partition(root) -> None:
    """写一个干净的分区：9 列、无 quote_ts（与真实 kline_etf_daily 一致）。"""
    part = root / "kline_etf_daily" / f"date={DAY}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["510300.SH", "508001.SH"],
        "date": [DAY, DAY],
        "open": [1.0, 1.0],
        "high": [1.1, 1.1],
        "low": [0.9, 0.9],
        "close": [1.0, 1.0],
        "volume": [100.0, 100.0],
        "amount": [100.0, 100.0],
        "source": [None, "gtimg_agg"],
    }).write_parquet(part)


def _write_state(root, kind: str) -> None:
    path = root / STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 1,
        "entries": [{
            "asset_type": "etf", "day": DAY.isoformat(), "symbol": "180101.SZ",
            "needs_raw": True, "needs_enriched": True,
            "kind": kind, "reason": "较前一交易日 少 1 只品种（容差 21）",
        }],
        "revisions": {},
    }, ensure_ascii=False), encoding="utf-8")


def _state(root) -> dict:
    return json.loads((root / STATE).read_text(encoding="utf-8"))


def test_symbol_regression_keeps_needs_raw(tmp_path):
    """少品种必须保留「原始日K未修」，否则修补计划会跳过它。"""
    _write_partition(tmp_path)
    _write_state(tmp_path, "symbol_regression")

    ic._refresh_known_issues(tmp_path, ["etf"], DAY)

    entry = _state(tmp_path)["entries"][0]
    assert entry["needs_raw"] is True
    assert entry["kind"] == "symbol_regression"


def test_other_kinds_still_downgrade_to_recompute(tmp_path):
    """单分区能判的异常照旧降级：分区已经没问题 → 只剩重算。"""
    _write_partition(tmp_path)
    _write_state(tmp_path, "invalid")

    ic._refresh_known_issues(tmp_path, ["etf"], DAY)

    entry = _state(tmp_path)["entries"][0]
    assert entry["needs_raw"] is False


def test_symbol_regression_reaches_repair_plan(tmp_path):
    """回归护栏：降级 bug 会让 plan_daily_repair 返回空计划。"""
    from app.services.repair_daily import plan_daily_repair

    _write_partition(tmp_path)
    _write_state(tmp_path, "symbol_regression")
    ic._refresh_known_issues(tmp_path, ["etf"], DAY)

    issues = [i for i in ic._known_issues(tmp_path, ["etf"], DAY)
              if i.kind == "symbol_regression"]
    assert len(issues) == 1
    targets = plan_daily_repair(issues)
    assert len(targets) == 1
    assert targets[0].asset_type == "etf"
    assert targets[0].day == DAY


def test_stale_entry_is_not_touched_by_refresh(tmp_path):
    """过期观测由 record_scan/assert_usable 处理，这里不再改写它的 needs_raw。

    `_refresh_known_issues` 跳过 symbol_regression 后，过期条目的清理仍由
    `record_scan`（`run_check` → `_make_report` 里调用）和 `assert_usable`
    的 stale 判定负责，不会因为本函数跳过而把历史观测重新变成阻塞。
    """
    _write_partition(tmp_path)
    _write_state(tmp_path, "symbol_regression")
    old = (date.today() - timedelta(days=40)).isoformat()
    path = tmp_path / STATE
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["day"] = old
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    ic._refresh_known_issues(tmp_path, ["etf"], DAY)

    entry = _state(tmp_path)["entries"][0]
    assert entry["day"] == old
    assert entry["needs_raw"] is True
