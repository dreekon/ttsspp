"""上游升级冲突面清单的结构守卫。

清单腐烂比没有清单更危险：路径删了、类别写错、baseline 丢了，升级时就会
误以为「都登记过」。这里只做不依赖 git 的结构校验；真正的 git 对比由
`scripts/ops/upgrade_surface.py` 负责。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "docs" / "upgrade-manifest.yaml"


def _manifest() -> dict:
    return yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_schema_and_paths_exist():
    payload = _manifest()
    assert payload["version"] == 1

    baseline = payload["baseline"]
    assert len(baseline["commit"]) == 40
    assert baseline["describe"] and baseline["version"]

    core = payload["core_patches"]
    assert core
    paths = [entry["path"] for entry in core]
    assert len(paths) == len(set(paths)), "core_patches 路径重复"
    for entry in core:
        assert entry["level"] in {"L1", "L2", "L3"}
        assert entry["purpose"].strip()
        assert isinstance(entry["patch_points"], list)
        assert isinstance(entry["tests"], list)
        assert (ROOT / entry["path"]).exists(), f"清单路径不存在: {entry['path']}"


def test_new_modules_are_declared_and_exist():
    payload = _manifest()
    modules = payload["new_modules"]
    assert modules
    paths = [entry["path"] for entry in modules]
    assert len(paths) == len(set(paths)), "new_modules 路径重复"
    for entry in modules:
        assert entry["kind"] in {"runtime", "ops"}
        assert entry["purpose"].strip()
        assert (ROOT / entry["path"]).exists(), f"新增模块不存在: {entry['path']}"


def test_upgrade_surface_script_exists():
    assert (ROOT / "scripts" / "ops" / "upgrade_surface.py").exists()


def test_upgrade_surface_excludes_custom_directories():
    """custom/ 是二开自动发现目录，不能被当成官方核心冲突面。"""
    path = ROOT / "scripts" / "ops" / "upgrade_surface.py"
    spec = importlib.util.spec_from_file_location("upgrade_surface", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module._is_core("backend/app/services/data_integrity.py") is True
    assert module._is_core("frontend/src/components/data/DataIntegrityPanel.tsx") is True
    assert module._is_core("backend/app/custom/assistant/routes.py") is False
    assert module._is_core("frontend/src/custom/review/Page.tsx") is False
