"""D19: ext 快照版本化与源失败 stale 标记。"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import polars as pl

from app.services import ext_data as ext_svc
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField


def _config(data_dir: Path, *, mode: str = "snapshot") -> ExtConfig:
    store = ExtConfigStore(data_dir)
    store.upsert(
        ExtConfig(
            id="snap",
            label="快照",
            mode=mode,
            fields=[ExtField("symbol", "string"), ExtField("value", "float")],
        )
    )
    return store.get("snap")


def _frame(value: float) -> pl.DataFrame:
    return pl.DataFrame({"symbol": ["000001.SZ"], "value": [value]})


def test_snapshot_overwrite_archives_previous_version(tmp_path: Path) -> None:
    config = _config(tmp_path)
    day1, day2 = date(2026, 11, 5), date(2026, 11, 6)

    ext_svc.write_ext_parquet(_frame(1.0), config, tmp_path, snapshot_date=day1)
    ext_svc.write_ext_parquet(_frame(2.0), config, tmp_path, snapshot_date=day2)

    cfg_dir = tmp_path / "ext_data" / "snap"
    archived = cfg_dir / "versions" / "2026-11-05" / "part.parquet"
    assert archived.exists()
    assert pl.read_parquet(archived)["value"].to_list() == [1.0]
    assert pl.read_parquet(cfg_dir / "part.parquet")["value"].to_list() == [2.0]

    manifest = json.loads((cfg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["current"]["as_of"] == "2026-11-06"
    assert manifest["current"]["rows"] == 1
    assert len(manifest["current"]["sha256"]) == 64
    assert {item["as_of"] for item in manifest["versions"]} == {"2026-11-05", "2026-11-06"}
    assert manifest["stale"] is False


def test_source_failure_marks_stale_without_overwriting(tmp_path: Path) -> None:
    config = _config(tmp_path)
    ext_svc.write_ext_parquet(_frame(1.0), config, tmp_path, snapshot_date=date(2026, 11, 5))
    cfg_dir = tmp_path / "ext_data" / "snap"
    before = (cfg_dir / "part.parquet").read_bytes()

    ext_svc.mark_ext_stale("snap", tmp_path, "upstream 500")

    assert (cfg_dir / "part.parquet").read_bytes() == before
    manifest = json.loads((cfg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["stale"] is True
    assert manifest["last_error"] == "upstream 500"
    status = ext_svc.ext_snapshot_status("snap", tmp_path)
    assert status["stale"] is True
    assert status["as_of"] == "2026-11-05"

    # 下一次成功写入清除 stale
    ext_svc.write_ext_parquet(_frame(3.0), config, tmp_path, snapshot_date=date(2026, 11, 6))
    manifest = json.loads((cfg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["stale"] is False
    assert manifest["last_error"] is None


def test_timeseries_write_records_current_without_archiving(tmp_path: Path) -> None:
    config = _config(tmp_path, mode="timeseries")
    ext_svc.write_ext_parquet(_frame(1.0), config, tmp_path, snapshot_date=date(2026, 11, 5))
    ext_svc.write_ext_parquet(_frame(2.0), config, tmp_path, snapshot_date=date(2026, 11, 6))

    cfg_dir = tmp_path / "ext_data" / "snap"
    manifest = json.loads((cfg_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["current"]["as_of"] == "2026-11-06"
    assert not (cfg_dir / "versions").exists()
    assert (cfg_dir / "timeseries" / "date=2026-11-05" / "part.parquet").exists()
    assert (cfg_dir / "timeseries" / "date=2026-11-06" / "part.parquet").exists()
