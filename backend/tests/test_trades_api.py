"""`/api/trades` 契约与本地 parquet 读路径回归。

交易流水 2026-11-13 起彻底脱离 LGDB：读侧只认 `data/user_trades/part.parquet`，
写侧只由 `scripts/trading/scripts/import_trades.py` 原子重写。本文件钉住三件事：

1. **API 契约不变** —— 返回结构、排序方向、过滤参数与分页语义；
2. **本地优先且不回退** —— 文件缺失/损坏时返回空 + 明确 error，不静默换源；
3. **导入幂等** —— 同一份导出重复导入不产生重复行，且不丢表里已有的其它流水。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.trades import router
from app.config import settings

REPO = Path(__file__).resolve().parents[2]
SAMPLE_XLS = REPO / "docs" / "samples" / "ths_trades_sample.xls"

_COLUMNS = {
    "date": pl.Utf8, "trade_date": pl.Utf8, "code": pl.Utf8, "name": pl.Utf8,
    "action": pl.Utf8, "qty": pl.Float64, "price": pl.Float64, "amount": pl.Float64,
    "fee": pl.Float64, "cash_balance": pl.Float64, "position_balance": pl.Float64,
    "market": pl.Utf8, "source": pl.Utf8, "updated_at": pl.Utf8, "seq": pl.Utf8,
}


def _row(date: str, seq: str, **kw) -> dict:
    base = {
        "date": date, "trade_date": date, "code": "600519", "name": "贵州茅台",
        "action": "买入", "qty": 100.0, "price": 10.0, "amount": 1000.0,
        "fee": 5.0, "cash_balance": 10000.0, "position_balance": 0.0,
        "market": "沪Ａ", "source": "ths_trades", "updated_at": "2026-11-13 10:00:00",
        "seq": seq,
    }
    base.update(kw)
    return base


@pytest.fixture
def client(tmp_path, monkeypatch):
    """把 data_dir 指到临时目录，写入固定样本后返回只挂了 trades 路由的客户端。"""
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    rows = [
        _row("2026-01-05", "s3", code="CASH", name="", action="银行转证券",
             qty=0.0, price=0.0, amount=5000.0, fee=0.0),
        _row("2026-01-06", "s1", code="600519", action="买入",
             qty=100.0, amount=1000.0, fee=5.0),
        _row("2026-01-07", "s2", code="000001", name="平安银行", action="买入",
             qty=200.0, price=8.0, amount=1600.0, fee=3.0),
        _row("2026-01-08", "s0", code="600519", action="卖出",
             qty=40.0, price=12.0, amount=480.0, fee=2.0),
    ]
    path = tmp_path / "user_trades" / "part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame(rows, schema_overrides=_COLUMNS).write_parquet(path)

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_list_returns_full_contract_newest_first(client):
    body = client.get("/api/trades", params={"limit": 5000}).json()

    assert body["total"] == 4
    assert "error" not in body
    assert [r["seq"] for r in body["items"]] == ["s0", "s2", "s1", "s3"]
    assert set(body["items"][0]) == set(_COLUMNS), "字段集合必须与表结构一致"
    assert body["items"][0]["date"] == "2026-01-08"
    assert body["items"][0]["qty"] == 40.0


def test_filters_and_limit_keep_total_semantics(client):
    by_code = client.get("/api/trades", params={"code": "600519"}).json()
    assert by_code["total"] == 2
    assert {r["seq"] for r in by_code["items"]} == {"s1", "s0"}

    by_action = client.get("/api/trades", params={"action": "卖出"}).json()
    assert {r["seq"] for r in by_action["items"]} == {"s0"}

    by_range = client.get("/api/trades", params={"start": "2026-01-06", "end": "2026-01-07"}).json()
    assert {r["seq"] for r in by_range["items"]} == {"s1", "s2"}

    no_cash = client.get("/api/trades", params={"include_cash": False}).json()
    assert no_cash["total"] == 3
    assert all(r["code"] != "CASH" for r in no_cash["items"])

    # total 是过滤后的总数，items 受 limit 截断
    limited = client.get("/api/trades", params={"limit": 2}).json()
    assert limited["total"] == 4
    assert len(limited["items"]) == 2


def test_missing_parquet_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)

    body = c.get("/api/trades").json()
    assert body == {"items": [], "total": 0, "error": "本地交易流水表为空或不可用"}

    health = c.get("/api/trades/health").json()
    assert health["ok"] is False
    assert health["source"] == "none"
    assert "import_trades.py" in health["error"]


def test_health_reports_local_scale(client):
    health = client.get("/api/trades/health").json()
    assert health == {
        "ok": True, "rows": 4, "days": 4,
        "first": "2026-01-05", "last": "2026-01-08",
        "source": "local_parquet",
    }


def test_summary_and_positions_use_same_rows(client):
    summary = client.get("/api/trades/summary").json()
    by_code = {item["code"]: item for item in summary["items"]}
    assert by_code["600519"]["buy_count"] == 1
    assert by_code["600519"]["sell_count"] == 1
    assert by_code["600519"]["net_qty"] == 60.0
    assert by_code["600519"]["fee"] == 7.0
    assert by_code["000001"]["net_qty"] == 200.0

    positions = client.get("/api/trades/positions").json()
    assert positions["count"] == 2
    by_code = {item["code"]: item for item in positions["items"]}
    assert by_code["600519"]["qty"] == 60.0
    assert by_code["600519"]["cost_amount"] == 600.0
    assert by_code["600519"]["last_date"] == "2026-01-08"
    assert by_code["000001"]["qty"] == 200.0


# ----------------------------------------------------------------------
# 导入脚本：幂等 + 原子写 + 不丢已有流水
# ----------------------------------------------------------------------


def _import_module():
    path = REPO / "scripts" / "trading" / "scripts" / "import_trades.py"
    spec = importlib.util.spec_from_file_location("import_trades_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def importer(tmp_path, monkeypatch):
    module = _import_module()
    monkeypatch.setattr(module, "LOCAL_PARQUET", tmp_path / "user_trades" / "part.parquet")
    return module


def test_import_is_idempotent(importer):
    rows = importer.read_rows(SAMPLE_XLS)
    records, _ = importer.to_records(rows)
    assert len(records) > 0

    first = importer.write_local(records)
    second = importer.write_local(importer.to_records(importer.read_rows(SAMPLE_XLS))[0])

    assert first == second == len(records)
    df = pl.read_parquet(importer.LOCAL_PARQUET)
    assert df.height == len(records)
    assert df.select(pl.struct(["date", "seq"]).n_unique()).item() == len(records)
    assert not importer.LOCAL_PARQUET.with_suffix(".parquet.tmp").exists()


def test_import_keeps_rows_not_present_in_new_export(importer):
    importer.LOCAL_PARQUET.parent.mkdir(parents=True)
    pl.DataFrame([_row("2020-01-02", "legacy")], schema_overrides=_COLUMNS).write_parquet(
        importer.LOCAL_PARQUET
    )

    records, _ = importer.to_records(importer.read_rows(SAMPLE_XLS))
    total = importer.write_local(records)

    assert total == len(records) + 1
    kept = pl.read_parquet(importer.LOCAL_PARQUET).filter(pl.col("seq") == "legacy")
    assert kept.height == 1
