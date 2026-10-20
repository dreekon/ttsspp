"""层次守卫: 服务层 (app/services) 不得反向 import API 层 (app.api)。

背景 — commit 6a3434f 把扩展数据「读取侧」原语从 ``app.api.ext_data`` /
``app.api.screener`` 上移到 ``app.services.ext_read``, 消灭了 ``quote_service`` 里
``from app.api.screener import _load_ext_value_maps`` 的 service→api 层次倒挂。
本测试用「棘轮 (ratchet) + 定点断言」把这次清理固定下来, 防止倒挂回归:

- 既有的 3 处延迟 service→api import (缓存失效回调, 注释注明规避循环依赖) 白名单放行;
- 任何**新增**的 service→api 倒挂都必须让测试变红;
- 本次迁出的私有名不得再由 ``app/`` 生产代码从 api 侧跨层导入;
- 迁出符号不得在 api 侧被重新定义 (只能一行式 re-export);
- api 侧 re-export 必须与服务层保持**对象同一性** (``screener._ext_value_map_cache.clear()``
  与 monkeypatch 语义依赖它; rebind 脱钩即视为回归)。

纯 AST 扫描 (不 shell 出 ruff, 规避 E501 等存量规则/配置差异), 不依赖真实 ``data/`` 目录。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"
SERVICES_DIR = APP_DIR / "services"

# ── 棘轮白名单 ────────────────────────────────────────────────────────────
# 既有的合法 service→api 延迟 import (缓存失效回调, 注释注明规避循环依赖, 非本任务范围)。
# 判定用 ⊆ 而非 =: 将来合法清理掉其中若干项时仍应通过, 但**新增**任何一项都必须失败。
ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/services/extend_history.py", "app.api.data"),
        ("app/services/data_integrity.py", "app.api.data"),
        ("app/services/quote_service.py", "app.api.overview"),
    }
)

# 本次从 api 层迁出到 app.services.ext_read 的 12 个符号 (保持原名, 逻辑逐字不变)。
MIGRATED_SYMBOLS: frozenset[str] = frozenset(
    {
        # 原 app.api.ext_data
        "_ext_data_dir",
        "_parquet_glob",
        "_partition_date",
        "_read_ext_dataframe",
        "_latest_sync_date",
        "_latest_sync_from_partitions",
        "_date_range",
        # 原 app.api.screener
        "_safe_ext_value",
        "_ext_value_map_cache",
        "_ext_parquet_signature",
        "_load_ext_value_maps",
        "_parse_ext_columns",
    }
)

# 迁出后, app/ 生产代码不应再从这些 api 模块跨层导入这些私有名。
FORBIDDEN_CROSS_LAYER: dict[str, frozenset[str]] = {
    "app.api.screener": frozenset({"_load_ext_value_maps"}),
    "app.api.ext_data": frozenset(
        {
            "_read_ext_dataframe",
            "_partition_date",
            "_parquet_glob",
            "_ext_data_dir",
            "_latest_sync_date",
            "_date_range",
        }
    ),
}


def _iter_python_files(root: Path) -> list[Path]:
    return sorted(root.glob("**/*.py"))


def _api_imports_in(path: Path) -> set[str]:
    """单个文件中所有指向 ``app.api`` 的导入模块名 (绝对导入)。

    覆盖 ``from app.api.X import ...`` (ImportFrom) 与 ``import app.api.X`` (Import)
    两种形态。含函数体内的延迟 import —— 层次倒挂不分顶层还是延迟。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module and node.module.startswith("app.api"):
                modules.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("app.api"):
                    modules.add(alias.name)
    return modules


def _service_to_api_imports() -> set[tuple[str, str]]:
    """扫描 app/services/**/*.py, 返回 {(相对路径, 被导入的 app.api 模块名)}。"""
    found: set[tuple[str, str]] = set()
    for path in _iter_python_files(SERVICES_DIR):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        for module in _api_imports_in(path):
            found.add((rel, module))
    return found


def _app_from_imports() -> list[tuple[str, str, frozenset[str]]]:
    """扫描 app/**/*.py, 返回 [(相对路径, 来源模块, 导入名字集合), ...]。"""
    records: list[tuple[str, str, frozenset[str]]] = []
    for path in _iter_python_files(APP_DIR):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = frozenset(alias.name for alias in node.names)
                records.append((rel, node.module, names))
    return records


# ── 1. 棘轮: 服务层不得新增走向 app.api 的 import ────────────────────────────

def test_no_new_service_to_api_imports() -> None:
    actual = _service_to_api_imports()
    unexpected = actual - ALLOWLIST
    assert not unexpected, (
        "检测到新增的 service→api 层次倒挂 (服务层不得反向 import API 层):\n"
        + "\n".join(f"  - {rel}: from {mod} import ..." for rel, mod in sorted(unexpected))
        + "\n设计: 跨层共享的读取原语应上移到 app.services (参见 app/services/ext_read.py)。"
    )


# ── 2. 定点: 本任务消灭的倒挂不得回归 ───────────────────────────────────────

def test_quote_service_no_longer_imports_api_screener() -> None:
    assert ("app/services/quote_service.py", "app.api.screener") not in _service_to_api_imports()


def test_ext_read_does_not_import_api_layer() -> None:
    from_ext_read = {mod for rel, mod in _service_to_api_imports() if rel == "app/services/ext_read.py"}
    assert from_ext_read == set(), f"app/services/ext_read.py 不应 import app.api, 实得: {sorted(from_ext_read)}"


# ── 3. 定点: 迁出私有名不得再由 app/ 生产代码跨层从 api 导入 ──────────────────

def test_migrated_private_names_not_imported_across_layers() -> None:
    offenders: list[str] = []
    for rel, module, names in _app_from_imports():
        forbidden = FORBIDDEN_CROSS_LAYER.get(module)
        if not forbidden:
            continue
        hit = names & forbidden
        if hit:
            offenders.append(f"  - {rel}: from {module} import {', '.join(sorted(hit))}")
    assert not offenders, (
        "迁出到 app.services.ext_read 的私有名不应再由 app/ 从 api 侧跨层导入:\n"
        + "\n".join(offenders)
    )


# ── 4. canonical 收敛: 迁出符号在 api 侧只能 re-export, 不得重新定义 ──────────

def test_migrated_symbols_not_redefined_in_api_layer() -> None:
    """api 侧只允许一行式 re-export; 顶层重新定义即视为倒挂回归。"""
    offenders: list[str] = []
    for path in _iter_python_files(APP_DIR / "api"):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:  # 只查模块级定义, 排除类方法 (如 mining._date_range)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in MIGRATED_SYMBOLS:
                offenders.append(f"  - {rel}: def {node.name}")
    assert not offenders, (
        "迁出符号在 api 层被重新定义 (应只从 app.services.ext_read re-export):\n"
        + "\n".join(offenders)
    )


# ── 5. 对象同一性: api 侧 re-export 必须绑定到服务层同一对象 ──────────────────

def test_screener_re_exports_are_object_identical() -> None:
    import app.api.screener as screener_api
    import app.services.ext_read as ext_read

    # tests/test_ext_time_field_latest_session.py 会 screener_api._ext_value_map_cache.clear(),
    # 必须是服务层那个 dict, 否则清了缓存也不生效 (假绿)。
    assert screener_api._ext_value_map_cache is ext_read._ext_value_map_cache
    assert screener_api._load_ext_value_maps is ext_read._load_ext_value_maps
    assert screener_api._parse_ext_columns is ext_read._parse_ext_columns


@pytest.mark.parametrize(
    ("api_module", "symbol"),
    [
        ("app.api.screener", "_ext_value_map_cache"),
        ("app.api.screener", "_load_ext_value_maps"),
        ("app.api.screener", "_parse_ext_columns"),
        ("app.api.watchlist", "_parse_ext_columns"),
        ("app.api.ext_data", "_read_ext_dataframe"),
        ("app.api.ext_data", "_partition_date"),
        ("app.api.ext_data", "_parquet_glob"),
        ("app.api.ext_data", "_ext_data_dir"),
        ("app.api.ext_data", "_latest_sync_date"),
        ("app.api.ext_data", "_latest_sync_from_partitions"),
        ("app.api.ext_data", "_date_range"),
    ],
)
def test_re_export_binds_to_same_object(api_module: str, symbol: str) -> None:
    import importlib

    api = importlib.import_module(api_module)
    import app.services.ext_read as ext_read

    assert getattr(api, symbol) is getattr(ext_read, symbol), (
        f"{api_module}.{symbol} 未绑定到 app.services.ext_read.{symbol} 同一对象 (re-export 脱钩)"
    )
