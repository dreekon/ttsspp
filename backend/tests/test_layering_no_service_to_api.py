"""层次棘轮: 服务层 (app/services) 不得**新增**反向 import API 层 (app.api)。

背景 — v0.3.9 升级 (2026-10-20) 的外挂收敛决定
-------------------------------------------------
二开曾把扩展数据「读取侧」原语上移到 ``app.services.ext_read``, 以消灭
``quote_service`` 里 ``from app.api.screener import _load_ext_value_maps`` 的倒挂。
但上游 v0.3.9 并未采纳该方向: 官方把 ``_load_ext_value_maps`` / ``_parse_ext_columns``
连同新的「日内多盘选盘 (@HH:MM)」语义继续留在 API 层, 且 v0.3.9 自身仍有 4 处
service→api 反向 import (见 ALLOWLIST 注释)。

按「优先跟随官方架构」原则, ``ext_read.py`` 已删除, 读取原语回归
``app.api.ext_data`` / ``app.api.screener``。因此本测试**不再**要求消灭倒挂
(那与上游架构相悖), 只保留一条棘轮:

- 已有倒挂 (含官方自带的 4 处) 白名单放行;
- 任何**新增**的 service→api 倒挂都必须让本测试变红。

判定用 ⊆ 而非 =: 将来合法清理掉其中若干项时仍应通过。

纯 AST 扫描, 不依赖真实 ``data/`` 目录。
"""
from __future__ import annotations

import ast
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"
SERVICES_DIR = APP_DIR / "services"

# ── 棘轮白名单 ────────────────────────────────────────────────────────────
# 判定用 ⊆ 而非 =: 将来合法清理掉其中若干项时仍应通过, 但**新增**任何一项都必须失败。
ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        # 上游 v0.3.9 自带 (官方架构, 非我们引入)
        ("app/services/data_integrity.py", "app.api.data"),
        ("app/services/extend_history.py", "app.api.data"),
        ("app/services/quote_service.py", "app.api.overview"),
        ("app/services/quote_service.py", "app.api.screener"),
        # 上游 v0.3.24 新增: 数据完整性修正后同时失效 regime 缓存, 与既有
        # quote_service → api.overview 同一模式 (官方架构, 非我们引入)
        ("app/services/quote_service.py", "app.api.regime"),
    }
)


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


# ── 棘轮: 服务层不得新增走向 app.api 的 import ──────────────────────────────

def test_no_new_service_to_api_imports() -> None:
    actual = _service_to_api_imports()
    unexpected = actual - ALLOWLIST
    assert not unexpected, (
        "检测到新增的 service→api 层次倒挂 (服务层不得反向 import API 层):\n"
        + "\n".join(f"  - {rel}: from {mod} import ..." for rel, mod in sorted(unexpected))
        + "\n若确属必要, 请在上游 v0.3.9 官方架构允许的范围内收敛, 或显式加入 ALLOWLIST 并说明理由。"
    )


# ── 定点: ext_read 已废弃, 不应再被任何生产代码引用 ─────────────────────────

def test_ext_read_module_removed() -> None:
    """v0.3.9 收敛后读取原语回归 api 层; ext_read.py 若复活说明改动方向漂移。"""
    assert not (SERVICES_DIR / "ext_read.py").exists(), (
        "app/services/ext_read.py 不应存在 (v0.3.9 已按官方架构回归 api 层)。"
        "若确需恢复, 请同步更新 docs/secondary-development-changelog.md。"
    )
