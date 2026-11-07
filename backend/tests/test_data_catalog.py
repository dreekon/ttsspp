from __future__ import annotations

import pytest

from app.services import data_catalog
from app.services.schema_registry import TABLES


def test_catalog_is_consistent_with_registry():
    assert data_catalog.validate_catalog() == []


def test_every_live_table_is_cataloged_and_maps_to_canonical():
    for table, schema in TABLES.items():
        if schema.layer != "live":
            continue
        spec = data_catalog.dataset_for_table(table)
        assert spec is not None, f"{table} 未进入 DataCatalog"
        assert spec.canonical == schema.canonical_table
        assert data_catalog.read_tables(spec.key, "live") == (table,)


def test_read_plan_orders_canonical_before_live():
    assert data_catalog.read_tables("stock.daily", "auto") == (
        "kline_daily", "kline_daily_live",
    )
    assert data_catalog.read_tables("stock.daily", "canonical") == ("kline_daily",)
    assert data_catalog.read_tables("stock.daily", "live") == ("kline_daily_live",)


def test_canonical_only_dataset_has_no_live_layer():
    assert data_catalog.read_tables("adj_factor", "auto") == ("adj_factor",)
    assert data_catalog.read_tables("adj_factor", "live") == ()


def test_unknown_phase_is_rejected():
    with pytest.raises(ValueError):
        data_catalog.normalize_phase("realtime")


def test_writer_allowed_uses_registry_owner():
    assert data_catalog.writer_allowed("kline_daily", "daily_pipeline")
    assert not data_catalog.writer_allowed("kline_daily", "realtime_quote")
    assert data_catalog.writer_allowed("kline_daily_live", "realtime_quote")
