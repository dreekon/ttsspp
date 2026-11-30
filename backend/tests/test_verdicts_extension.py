"""判据账本契约测试：存储 CRUD、三态、事后锁定、到期判定。

判据账本是纯 L2 外挂，测试只覆盖自身契约，不触碰核心链路。
"""

from datetime import date

import pytest

from app.custom.verdicts.store import (
    VerdictStore,
    due_is_overdue,
    effective_due,
    written_is_after_market_lock,
)


@pytest.fixture
def store(tmp_path):
    return VerdictStore(tmp_path)


def _record(verdict_id="v_test", due="2026-12-03", written_at="2026-11-29T09:00:00+08:00"):
    return {
        "id": verdict_id,
        "written_at": written_at,
        "after_market_lock": written_is_after_market_lock(written_at),
        "symbol": "603629.SH",
        "name": "利通电子",
        "type": "decision_point",
        "statement": "三日不创新高则减仓",
        "direction": "up",
        "threshold": None,
        "due": due,
        "status": "pending",
        "facts": [],
        "facts_source": None,
        "thesis": "复盘结论",
        "updated_at": written_at,
    }


def test_create_and_list(store):
    store.create(_record())
    records = store.list()
    assert len(records) == 1
    assert records[0]["statement"] == "三日不创新高则减仓"


def test_resolve_sets_status(store):
    store.create(_record())
    resolved = store.resolve("v_test", "met")
    assert resolved is not None
    assert resolved["status"] == "met"
    assert store.list()[0]["status"] == "met"


def test_resolve_missing_returns_none(store):
    assert store.resolve("v_nope", "met") is None


def test_resolve_rejects_bad_status(store):
    store.create(_record())
    with pytest.raises(ValueError):
        store.resolve("v_test", "won")


def test_delete(store):
    store.create(_record())
    assert store.delete("v_test") is True
    assert store.list() == []
    assert store.delete("v_test") is False


def test_list_sorted_by_due(store):
    store.create(_record("v1", due="2026-12-05"))
    store.create(_record("v2", due="2026-12-01"))
    records = store.list()
    assert [r["id"] for r in records] == ["v2", "v1"]


def test_skips_corrupt_line(store, tmp_path):
    store.create(_record())
    # 直接往文件里塞一行坏 JSON
    with store.path.open("a", encoding="utf-8") as fh:
        fh.write("{bad json\n")
    assert len(store.list()) == 1


def test_written_is_after_market_lock_before_0915():
    # 09:15 之前写入不算事后
    assert written_is_after_market_lock("2026-11-29T09:00:00+08:00") is False
    assert written_is_after_market_lock("2026-11-29T09:15:00+08:00") is False


def test_written_is_after_market_lock_after_0915():
    assert written_is_after_market_lock("2026-11-29T09:16:00+08:00") is True
    assert written_is_after_market_lock("2026-11-29T14:00:00+08:00") is True


def test_written_is_after_market_lock_missing_is_after():
    assert written_is_after_market_lock(None) is True
    assert written_is_after_market_lock("") is True


def test_due_not_overdue():
    is_due, days = due_is_overdue("2026-12-10", date(2026, 12, 3))
    assert is_due is False
    assert days < 0


def test_due_today_is_overdue():
    is_due, days = due_is_overdue("2026-12-03", date(2026, 12, 3))
    assert is_due is True
    assert days == 0


def test_due_past_is_overdue():
    is_due, days = due_is_overdue("2026-12-01", date(2026, 12, 3))
    assert is_due is True
    assert days == 2


def test_due_bad_format_not_overdue():
    is_due, _ = due_is_overdue("bad-date", date(2026, 12, 3))
    assert is_due is False


def test_effective_due_trading_day_unchanged():
    # 2026-12-03 是周四（交易日），不顺延
    def is_trading(d):
        return d.weekday() < 5

    def next_trading(d):
        return d

    assert effective_due("2026-12-03", date(2026, 12, 3), is_trading, next_trading) == "2026-12-03"


def test_effective_due_weekend_rolls_forward():
    # 2026-12-05 是周六，顺延到下一交易日周一 12-07
    def is_trading(d):
        return d.weekday() < 5

    def next_trading(d):
        # 简化：顺延到下一个周一
        from datetime import timedelta

        nxt = d
        while nxt.weekday() >= 5:
            nxt = nxt + timedelta(days=1)
        return nxt

    assert effective_due("2026-12-05", date(2026, 12, 4), is_trading, next_trading) == "2026-12-07"


def test_effective_due_past_due_keeps_original():
    # 已过期的判据不再顺延，保持原 due
    def is_trading(d):
        return False

    def next_trading(d):
        from datetime import timedelta

        return d + timedelta(days=1)

    assert effective_due("2026-12-01", date(2026, 12, 10), is_trading, next_trading) == "2026-12-01"


def test_mark_reminded(store):
    store.create(_record())
    marked = store.mark_reminded("v_test")
    assert marked is not None
    assert marked["reminded"] is True
    assert store.list()[0]["reminded"] is True


def test_mark_reminded_missing_returns_none(store):
    assert store.mark_reminded("v_nope") is None

