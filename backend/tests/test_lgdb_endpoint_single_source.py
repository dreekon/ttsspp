"""LGDB 端点单一真源 (`app.services.lgdb_endpoint`) 回归。

2026-11-01 读服务从 10.10.10.15:7899 迁到 10.10.10.10:7899, 当时散落硬编码
漏改 11 处、全部打到已停服的备份机。本测试钉住两件事:
  1. 默认端点与 `LGDB_URL` 环境变量覆盖的语义 (模块级常量 import 时求值一次);
  2. 所有消费者模块引用的是同一个真源, 而不是各自留一份字面量。

纯逻辑, 不触网。
"""
from __future__ import annotations

import importlib

import pytest

from app.services import lgdb_endpoint

NAS_ENDPOINT = "http://10.10.10.10:7899"

# 2026-11-01 收口的 12 个消费者: (模块路径, 模块内持有的常量名)
CONSUMERS = [
    ("app.services.lgdb_fetch", "LGDB_URL"),
    ("app.services.index_sync", "_LGDB_URL"),
    ("app.services.backfill_minute_from_lgdb", "LGDB_URL"),
    ("app.services.lgdb_adj_factor_backfill", "LGDB_URL"),
    ("app.services.lgdb_backfill_lof_etf", "LGDB_URL"),
    ("app.services.lgdb_backfill_lof_minute", "LGDB_URL"),
    ("app.services.lgdb_daily_ext_backfill", "LGDB_URL"),
    ("app.services.lgdb_daily_ohlcv_backfill", "LGDB_URL"),
    ("app.services.lgdb_minute_backfill", "LGDB_URL"),
    ("app.services.lgdb_quality_audit", "LGDB_URL"),
]

# 这三个模块 2026-11-06 起改为调用 `services/lgdb_fetch.py`（M13 统一退避），
# 自身不再持有端点常量 —— 反向钉住它们不许再出现写死的地址。
DELEGATING_MODULES = [
    "app.services.s10_momentum",
    "app.api.s10_premium",
    "app.api.trades",
]


@pytest.fixture
def fresh_endpoint(monkeypatch):
    """在可撤销的环境变量下 reload 端点模块, 结束后恢复默认求值结果。"""
    def _load(**env: str) -> str:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        try:
            mod = importlib.reload(lgdb_endpoint)
            return mod.LGDB_URL
        finally:
            for key in env:
                monkeypatch.delenv(key, raising=False)

    yield _load
    importlib.reload(lgdb_endpoint)


def test_default_endpoint_points_to_nas():
    assert lgdb_endpoint.DEFAULT_LGDB_URL == NAS_ENDPOINT


def test_get_lgdb_url_returns_default_without_env(monkeypatch):
    monkeypatch.delenv("LGDB_URL", raising=False)
    assert lgdb_endpoint.get_lgdb_url() == NAS_ENDPOINT


def test_get_lgdb_url_honours_env_override(monkeypatch):
    monkeypatch.setenv("LGDB_URL", "http://127.0.0.1:9999")
    assert lgdb_endpoint.get_lgdb_url() == "http://127.0.0.1:9999"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("http://upstream:7899/", "http://upstream:7899"),
        ("http://upstream:7899//", "http://upstream:7899"),
        ("http://upstream:7899", "http://upstream:7899"),
    ],
)
def test_get_lgdb_url_strips_trailing_slash(monkeypatch, raw, expected):
    monkeypatch.setenv("LGDB_URL", raw)
    assert lgdb_endpoint.get_lgdb_url() == expected


def test_blank_env_falls_back_to_default(monkeypatch):
    """空字符串环境变量视作未设置 —— 不能变成空端点。"""
    monkeypatch.setenv("LGDB_URL", "")
    assert lgdb_endpoint.get_lgdb_url() == NAS_ENDPOINT


def test_module_constant_is_evaluated_at_import(fresh_endpoint):
    """模块级常量 import 时求值一次: 新值只在 reload/新进程后生效。"""
    assert fresh_endpoint(LGDB_URL="http://127.0.0.1:9999") == "http://127.0.0.1:9999"
    # 环境变量已撤销, 但常量仍是 reload 时的快照 —— 这正是「改环境变量需重启进程」的体现
    assert lgdb_endpoint.get_lgdb_url() == NAS_ENDPOINT
    assert lgdb_endpoint.LGDB_URL == "http://127.0.0.1:9999"
    importlib.reload(lgdb_endpoint)
    assert lgdb_endpoint.LGDB_URL == NAS_ENDPOINT


@pytest.mark.parametrize("module_path, attr", CONSUMERS)
def test_consumers_share_the_same_endpoint(module_path, attr):
    mod = importlib.import_module(module_path)
    url = getattr(mod, attr)
    assert url == lgdb_endpoint.LGDB_URL, f"{module_path}.{attr} 未走单一真源"
    assert "10.10.10.15" not in url, f"{module_path} 仍指向已停服的备份机"


@pytest.mark.parametrize("module_path", DELEGATING_MODULES)
def test_delegating_modules_have_no_hardcoded_endpoint(module_path):
    """改走 lgdb_fetch 后自身不得再写死地址（否则又是一份会漂的真源）。"""
    import inspect

    mod = importlib.import_module(module_path)
    source = inspect.getsource(mod)
    assert "10.10.10." not in source, f"{module_path} 里出现了写死的 LGDB 地址"
    assert "7899" not in source, f"{module_path} 里出现了写死的 7899 端口"
