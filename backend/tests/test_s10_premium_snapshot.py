"""`build_premium_snapshot()` 与 `GET /api/s10/premium` 的契约守卫。

## 为什么有这个文件

2026-11-23 的一次重构（`build_premium_snapshot` 从路由里抽成独立函数）漏改了
函数体内的一行 `repo = getattr(request.app.state, "repo", None)` —— 而新函数
签名里根本没有 `request` 参数。Python 不会在 import 时报错，要等**真正调用**
才抛 `NameError`，结果三条链路同时炸：

- `GET /api/s10/premium` → 500
- `market_recap` 复盘装配 → 日志「S10 快照装配失败」
- `daily_pipeline` 定时复盘 → 同上

当时全量 5749 个测试全绿，因为**没有任何测试真正调用过这个函数**：既有测试只
断言路由的 scope（`test_api_gateway`）和端点存在（`test_openapi_contract`），
`test_fund_nav_source_pref` 只测了 `_load_navs()`。

本文件补上这个缺口：直接调用路由与函数本体的两条路径，并锁住 `nav_lag` 契约。

## 边界

全部用假 `quote_service` / 假 repo，不读真实行情、不联网、不碰 `data/`。
"""
from __future__ import annotations

from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import s10_premium
from app.api.s10_premium import build_premium_snapshot, nav_date_summary


class _FakeRepo:
    """最小 repo：S10 快照只用到 store.data_dir 与动量读盘，这里都返回空。"""

    class store:  # noqa: N801 — 与真实 repo.store.data_dir 的形状对齐
        data_dir = None

    def get_enriched_latest_asset(self, asset_type: str):  # noqa: ARG002
        return pl.DataFrame(), None

    def get_name_map(self, symbols):  # noqa: ARG002
        return {}


class _FakeQuoteService:
    """S10 快照只依赖 get_quotes_compat() 与注入的 _repo。"""

    def __init__(self, quotes: pl.DataFrame | None = None, repo=None) -> None:
        self._quotes = quotes if quotes is not None else pl.DataFrame()
        self._repo = repo

    def get_quotes_compat(self) -> pl.DataFrame:
        return self._quotes


@pytest.fixture
def quiet_navs(monkeypatch):
    """把净值读盘固定成两只：一只当日、一只滞后，便于断言 nav_lag。"""

    def _fake_load_navs():
        return {
            "159915": {"date": "2026-11-20", "nav": 2.2269, "acc_nav": None, "src": "fake"},
            "513100": {"date": "2026-11-19", "nav": 1.773, "acc_nav": None, "src": "fake"},
        }

    monkeypatch.setattr(s10_premium, "_load_navs", _fake_load_navs)
    monkeypatch.setattr(s10_premium, "recent_available_days", lambda *a, **k: [])
    monkeypatch.setattr(s10_premium, "s10_momentum", SimpleNamespace(
        compute=lambda codes, prices, repo=None: {
            c: {"slope": None, "rank": None, "in_pool": False, "atr14": None,
                "kline_date": None, "basis": None}
            for c in codes
        },
        strategy_params=lambda: {},
    ))
    monkeypatch.setattr(s10_premium, "_detect_premium_events", lambda items: None)
    return None


# ── 1. 防回归：函数体内不得引用 request ──────────────────────────────


def test_build_premium_snapshot_none_qs_does_not_raise():
    """qs=None 必须走「未就绪」分支并返回，而不是抛 NameError。

    这是 2026-11-23 那次 500 的最小复现：只要函数体里引用未定义的 `request`，
    这条就会以 `NameError: name 'request' is not defined` 失败。
    """
    out = build_premium_snapshot(None)
    assert out["items"] == []
    assert out["warn_count"] == 0
    assert out["error"] == "quote_service not ready"


def test_build_premium_snapshot_accepts_explicit_repo(quiet_navs):
    """显式传 repo 时照常出结果；这条锁死「函数签名必须收 repo」这一契约。"""
    qs = _FakeQuoteService()
    out = build_premium_snapshot(qs, repo=_FakeRepo())
    assert "items" in out
    assert "error" not in out


def test_build_premium_snapshot_falls_back_to_qs_repo(quiet_navs):
    """不传 repo（服务侧调用形态）时回退 quote_service 注入的 _repo，不抛错。"""
    qs = _FakeQuoteService(repo=_FakeRepo())
    out = build_premium_snapshot(qs)
    assert "items" in out


# ── 2. 端点级：真调一次，防「函数没被任何测试调用」再次发生 ─────────


def test_premium_endpoint_returns_200(quiet_navs):
    """`GET /api/s10/premium` 必须 200。原 bug 在这里直接 500。"""
    app = FastAPI()
    # router 自带 prefix="/api/s10"，这里不能再加一层
    app.include_router(s10_premium.router)
    app.state.quote_service = _FakeQuoteService()
    app.state.repo = _FakeRepo()

    resp = TestClient(app).get("/api/s10/premium")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "items" in body
    assert "nav_lag" in body


# ── 3. nav_lag 契约 ────────────────────────────────────────────────


def test_nav_date_summary_returns_latest_and_lag():
    """顶层 nav_date 取**最新**日；比它旧的按 symbol 列进 nav_lag。

    改前是 `next((i["nav_date"] ...))`——items 按溢价降序排，滞后标的恰好在前，
    页头会显示成最旧那天。这条锁住「取最大值」与「滞后清单」两个语义。
    """
    items = [
        {"symbol": "513100.SH", "name": "纳指ETF国泰", "nav_date": "2026-11-19"},
        {"symbol": "159915.SZ", "name": "创业板ETF易方达", "nav_date": "2026-11-20"},
        {"symbol": "511880.SH", "name": "银华日利ETF", "nav_date": "2026-11-20"},
    ]
    out = nav_date_summary(items)
    assert out["nav_date"] == "2026-11-20"
    assert [x["symbol"] for x in out["nav_lag"]] == ["513100.SH"]
    assert out["nav_lag"][0]["nav_date"] == "2026-11-19"


def test_nav_date_summary_all_same_day_has_empty_lag():
    items = [
        {"symbol": "159915.SZ", "name": "创业板ETF易方达", "nav_date": "2026-11-20"},
        {"symbol": "511880.SH", "name": "银华日利ETF", "nav_date": "2026-11-20"},
    ]
    out = nav_date_summary(items)
    assert out["nav_date"] == "2026-11-20"
    assert out["nav_lag"] == []


def test_nav_date_summary_handles_missing_dates():
    """净值全缺时两个字段都要有值，前端才不会因 undefined 崩。"""
    out = nav_date_summary([{"symbol": "159915.SZ", "name": "x", "nav_date": None}])
    assert out == {"nav_date": None, "nav_lag": []}
