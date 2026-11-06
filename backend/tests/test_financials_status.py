"""财务状态三态（M8）：capable / scheduled / landed 必须能区分。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.api import financials as api


class _Capset:
    def has(self, _cap) -> bool:
        return True


def _request(data_dir: Path, *, scheduler=None):
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                capabilities=_Capset(),
                repo=SimpleNamespace(store=SimpleNamespace(data_dir=data_dir)),
                financial_scheduler=scheduler,
            )
        )
    )


class _Scheduler:
    def __init__(self, *, syncing=False, last_sync=None, running=False):
        self.is_syncing = syncing
        self.last_sync = last_sync or {}
        self._running = running


def test_never_pulled_when_no_files(tmp_path):
    out = api.financial_status(_request(tmp_path, scheduler=_Scheduler()))

    assert out["available"] is True
    assert out["landed"] is False
    assert out["reason"] == "never_pulled"
    assert out["schedule"] == "manual"


def test_syncing_reason_wins_over_never_pulled(tmp_path):
    out = api.financial_status(_request(tmp_path, scheduler=_Scheduler(syncing=True)))

    assert out["syncing"] is True
    assert out["reason"] == "syncing"


def test_landed_when_partition_has_rows(tmp_path):
    out_dir = tmp_path / "financials" / "income"
    out_dir.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600519.SH", "000001.SZ"]}).write_parquet(
        out_dir / "part.parquet"
    )
    out = api.financial_status(
        _request(tmp_path, scheduler=_Scheduler(last_sync={"income": "2026-11-06T09:00:00Z"}))
    )

    assert out["landed"] is True
    assert out["reason"] is None
    assert out["tables"]["income"] == {"rows": 2, "symbols": 2}
    assert out["tables"]["metrics"] == {"rows": 0, "symbols": 0}


def test_empty_source_after_sync_attempt(tmp_path):
    out = api.financial_status(
        _request(tmp_path, scheduler=_Scheduler(last_sync={"income": "2026-11-06T09:00:00Z"}))
    )

    assert out["landed"] is False
    assert out["reason"] == "empty_source"


def test_auto_schedule_reported(tmp_path):
    out = api.financial_status(_request(tmp_path, scheduler=_Scheduler(running=True)))

    assert out["schedule"] == "auto"
