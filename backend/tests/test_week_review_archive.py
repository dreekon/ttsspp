"""周复盘归入统一复盘的测试。

2026-11-23: 周复盘不再推 wb_tasks 看板, 改为写进 `market_recap_reports`
(kind="week"), 由复盘页的历史列表统一展示。这里只验证落盘契约,
不撞真实 LLM / 真实网络。
"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from app.services import market_recap_reports, week_review


@pytest.fixture()
def captured(monkeypatch):
    saved: list[dict] = []
    monkeypatch.setattr(market_recap_reports, "save_report",
                        lambda r: saved.append(r) or r)
    # 只造"本周有素材"的最小条件, 绕开真实的文件拼装
    monkeypatch.setattr(week_review, "_collect",
                        lambda mon, fri: ("素材正文", ["11-16", "11-17"], ["11-18"]))
    monkeypatch.setattr(week_review, "_last_complete_week",
                        lambda today=None: (date(2026, 11, 16), date(2026, 11, 20)))

    async def _fake_stream(messages, temperature=0.3, timeout=300.0):
        return "# 周复盘正文"

    monkeypatch.setattr(week_review, "_stream_report", _fake_stream)
    return saved


def test_week_review_archives_with_kind_week(captured, tmp_path, monkeypatch):
    monkeypatch.setattr(week_review, "NEWS_OUT_DIR", tmp_path)
    out = asyncio.run(week_review.analyze_week_review())
    assert out["ok"] is True
    assert len(captured) == 1
    rec = captured[0]
    assert rec["kind"] == "week"
    assert rec["as_of"] == "2026-11-20"
    assert rec["range"] == ["2026-11-16", "2026-11-20"]
    assert rec["content"] == "# 周复盘正文"
    # 素材天数要写进摘要, 否则历史列表上看不出这周缺了哪天
    assert "2/5" in rec["summary"]
    assert "11-18" in rec["summary"]


def test_week_review_no_longer_pushes_to_wb_board():
    """周复盘不得再推 wb_tasks —— 复盘统一在复盘页看。"""
    assert not hasattr(week_review, "_push_wb")
