from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.data_providers.custom.config import AuthConfig, CustomSourceConfig, DatasetConfig
from app.services import read_model


def _cfg() -> CustomSourceConfig:
    return CustomSourceConfig(
        name="custom",
        display_name="Custom",
        auth=AuthConfig(),
        datasets={
            "daily": DatasetConfig(url="http://bridge/daily"),
            "minute": DatasetConfig(url="http://bridge/minute"),
            "fund_nav": DatasetConfig(url="http://bridge/nav"),
        },
    )


def test_off_mode_keeps_every_url(monkeypatch):
    monkeypatch.delenv("TSP_READ_MODEL_MODE", raising=False)
    monkeypatch.delenv("TSP_READ_MODEL_URL", raising=False)
    assert read_model.route_for("daily") == "direct"
    assert read_model.route_url("daily", "http://bridge/daily") == "http://bridge/daily"
    cfg = read_model.apply_to_config(_cfg())
    assert cfg.datasets["daily"].url == "http://bridge/daily"
    assert cfg.datasets["fund_nav"].url == "http://bridge/nav"


def test_on_mode_routes_only_market_datasets(monkeypatch):
    monkeypatch.setenv("TSP_READ_MODEL_MODE", "on")
    monkeypatch.setenv("TSP_READ_MODEL_URL", "http://read-model")

    for dataset in ("daily", "minute", "full_minute", "adj_factor", "realtime"):
        assert read_model.route_for(dataset) == "read_model"
    for dataset in ("fund_nav", "sector", "sentiment", "lhb", "margin", "moneyflow"):
        assert read_model.route_for(dataset) == "direct"

    cfg = read_model.apply_to_config(_cfg())
    assert cfg.datasets["daily"].url == "http://read-model"
    assert cfg.datasets["minute"].url == "http://read-model"
    # 旁路表即使出现在配置里也绝不替换
    assert cfg.datasets["fund_nav"].url == "http://bridge/nav"


def test_shadow_mode_does_not_switch(monkeypatch):
    monkeypatch.setenv("TSP_READ_MODEL_MODE", "shadow")
    monkeypatch.setenv("TSP_READ_MODEL_URL", "http://read-model")
    assert read_model.route_for("daily") == "direct"
    assert read_model.route_url("daily", "http://bridge/daily") == "http://bridge/daily"


def test_unknown_dataset_defaults_to_direct(monkeypatch):
    monkeypatch.setenv("TSP_READ_MODEL_MODE", "on")
    monkeypatch.setenv("TSP_READ_MODEL_URL", "http://read-model")
    assert read_model.route_for("brand_new_table") == "direct"


def test_snapshot_status_missing_fresh_stale_and_late(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TSP_READ_MODEL_SNAPSHOT_DIR", str(tmp_path))
    assert read_model.snapshot_status()["state"] == "missing"

    now = datetime.now(timezone.utc)
    current = {
        "snapshot_id": "abc",
        "generated_at": now.isoformat(timespec="seconds"),
        "source_manifest_sha256": "def",
    }
    (tmp_path / "current.json").write_text(json.dumps(current), encoding="utf-8")
    assert read_model.snapshot_status(now=now)["state"] == "fresh"

    current["generated_at"] = (now - timedelta(hours=48)).isoformat(timespec="seconds")
    (tmp_path / "current.json").write_text(json.dumps(current), encoding="utf-8")
    assert read_model.snapshot_status(now=now)["state"] == "late"

    (tmp_path / "stale.json").write_text(
        json.dumps({"stale": True, "reason": "publish failed"}), encoding="utf-8"
    )
    status = read_model.snapshot_status(now=now)
    assert status["state"] == "stale"
    assert status["error"] == "publish failed"


def test_status_exposes_boundary(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TSP_READ_MODEL_MODE", "on")
    monkeypatch.setenv("TSP_READ_MODEL_URL", "http://read-model")
    monkeypatch.setenv("TSP_READ_MODEL_SNAPSHOT_DIR", str(tmp_path))
    payload = read_model.status()
    assert payload["mode"] == "on"
    assert payload["routes"]["daily"] == "read_model"
    assert payload["routes"]["fund_nav"] == "direct"
    assert payload["snapshot"]["state"] == "missing"


def test_require_snapshot_fails_closed_only_for_market_datasets(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("TSP_READ_MODEL_REQUIRE_SNAPSHOT", "1")
    monkeypatch.setenv("TSP_READ_MODEL_SNAPSHOT_DIR", str(tmp_path))
    cfg = read_model.apply_to_config(_cfg())
    # 行情数据集被移除；旁路表保留
    assert "daily" not in cfg.datasets
    assert "minute" not in cfg.datasets
    assert "fund_nav" in cfg.datasets
    ok, reason = read_model.snapshot_gate()
    assert ok is False and "missing" in reason

    (tmp_path / "current.json").write_text(
        json.dumps(
            {
                "snapshot_id": "abc",
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )
    ok, reason = read_model.snapshot_gate()
    assert ok is True and reason is None
