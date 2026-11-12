"""LGDB 采集脚本（第三个写者）的契约：不得窄化、不得依赖 backend venv。

这个脚本是 0-5 里唯一**真的把盘上数据写坏**的写者，而它连续 4 天写盘失败
（11-07 ~ 11-10）没有任何告警：launchd 只记 `rc=1`，11-11 又因为「0 个事件」
提前 return 0，把故障掩盖成「今天没除权」。两条失败各有独立成因，分别测：

1. **窄写者**：旧代码 `existing.select([三列])` 再 `keep="first"`，一次落盘就
   删掉流水线回填的 5 个明细列和 `source`（2026-11-06 19:46 盘上文件即此）；
2. **错误的 venv 依赖**：旧代码 import `app.tickflow.repository` 拿写者守卫，
   那条链要 `pydantic_settings`，而脚本跑在 trading venv（只有 requests +
   polars）→ 每天写盘前 `ModuleNotFoundError`。

用 `importlib` 按路径加载：脚本不在 backend 包里。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import adj_factor_store

ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = ROOT / "scripts" / "trading" / "scripts" / "collect_etf_adj_factor.py"

ETF = "510300.SH"
D = date(2026, 7, 15)


def _load_script():
    """按路径加载脚本模块；`lgdb_client` 用桩顶掉，测试全程离线。

    真 `lgdb_client` 模块级 `import requests`，而 backend venv 只有 httpx ——
    这正是脚本跑在 trading venv 的原因。契约测试不该为此拉网络依赖。
    """
    if not _SCRIPT.exists():
        pytest.skip(f"采集脚本不存在: {_SCRIPT}")
    if "lgdb_client" not in sys.modules:
        stub = types.ModuleType("lgdb_client")
        stub.LGDB_URL = "http://127.0.0.1:0"
        stub.LgdbClient = type("LgdbClient", (), {})
        sys.modules["lgdb_client"] = stub
    spec = importlib.util.spec_from_file_location("collect_etf_adj_factor_ut", _SCRIPT)
    if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失
        pytest.skip(f"无法加载: {_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_script_loads_without_backend_only_deps(monkeypatch):
    """脚本模块本身不得在导入期拉起 pydantic/httpx（trading venv 没有）。

    这条挡的是「又有人在模块级 import app.tickflow.repository」——
    11-07 的崩溃就是那条 import 引起的。
    """
    import builtins

    real_import = builtins.__import__

    def guard(name, *args, **kwargs):
        if name.split(".")[0] in {"pydantic", "pydantic_settings", "httpx", "fastapi"}:
            raise ModuleNotFoundError(f"trading venv 里没有 {name}")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guard)
    _load_script()


def test_atomic_write_preserves_detail_columns(tmp_path):
    """核心回归：3 列事件写盘后，存量明细列与 source 必须还在。"""
    script = _load_script()
    out = tmp_path / "adj_factor_etf" / "all.parquet"
    out.parent.mkdir(parents=True)
    pl.DataFrame([{
        "symbol": ETF, "trade_date": D, "ex_factor": 1.5,
        "dividend": 0.12, "bonus": 0.05, "allot": 0.0,
        "allot_price": 0.0, "prev_close": 4.0, "source": "provider",
    }]).write_parquet(out)

    # 采集脚本产出的形状：3 列，无 source
    script.atomic_write(
        pl.DataFrame([{"symbol": "159915.SZ", "trade_date": D, "ex_factor": 3.0}]),
        out,
    )

    stored = pl.read_parquet(out)
    assert stored.height == 2
    assert set(adj_factor_store.ADJ_DETAIL_COLS) <= set(stored.columns)
    assert "source" in stored.columns
    old = stored.filter(pl.col("symbol") == ETF)
    assert old["dividend"][0] == 0.12
    assert old["prev_close"][0] == 4.0


def test_atomic_write_keeps_provider_value_over_lgdb(tmp_path):
    """同键冲突：provider 值优先，LGDB 只补缺口（信任序，不是到达顺序）。"""
    script = _load_script()
    out = tmp_path / "adj_factor_etf" / "all.parquet"
    out.parent.mkdir(parents=True)
    pl.DataFrame([{
        "symbol": ETF, "trade_date": D, "ex_factor": 1.5, "source": "provider",
    }]).write_parquet(out)

    script.atomic_write(
        pl.DataFrame([{"symbol": ETF, "trade_date": D, "ex_factor": 9.9}]), out,
    )

    stored = pl.read_parquet(out)
    assert stored.height == 1
    assert stored["ex_factor"][0] == 1.5
    assert stored["source"][0] == "provider"


def test_atomic_write_rejects_foreign_writer(tmp_path, monkeypatch):
    """写者守卫仍在：脚本必须声明 owner 身份才写得进 canonical 表。

    换掉 registry 里的 owner（而不是脚本里的 writer 字面量），模拟「这张表换了
    owner，脚本却还在用旧身份」—— 守卫必须拒绝，而不是静默写入。
    """
    script = _load_script()
    out = tmp_path / "adj_factor_etf" / "all.parquet"
    out.parent.mkdir(parents=True)

    import dataclasses

    from app.services import schema_registry

    real = schema_registry.TABLES["adj_factor_etf"]
    monkeypatch.setitem(
        schema_registry.TABLES, "adj_factor_etf",
        dataclasses.replace(real, owner="someone_else"),
    )
    with pytest.raises(Exception):
        script.atomic_write(
            pl.DataFrame([{"symbol": ETF, "trade_date": D, "ex_factor": 1.5}]), out,
        )
    assert not out.exists()


def test_script_marks_rows_as_derived_lgdb():
    """采集行的 source 必须是 derived_lgdb，不能冒充 provider。

    冒充 provider 会让它在信任序里与流水线同权，于是又变成「谁最后跑谁说话」。
    """
    script = _load_script()
    assert "derived_lgdb" in adj_factor_store.SOURCE_RANK
    # 与 derived 同级：都是反推，只是依据的源表不同
    assert (
        adj_factor_store.SOURCE_RANK["derived_lgdb"]
        == adj_factor_store.SOURCE_RANK["derived"]
    )
    src = _SCRIPT.read_text(encoding="utf-8")
    assert 'pl.lit("derived_lgdb")' in src
