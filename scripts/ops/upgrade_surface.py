#!/usr/bin/env python3
"""上游升级冲突面审计。

`docs/upgrade-manifest.yaml` 把「改过的官方文件」与「纯新增文件」分开。
本脚本用 git 对比当前工作区与清单里的 baseline，回答两个问题：

1. 有没有改了官方文件、却没登记进 core_patches 的（升级时必炸的隐性分叉）；
2. 清单里登记的文件/新增模块是否还存在（防止清单腐烂）。

用法：
    backend/.venv/bin/python scripts/ops/upgrade_surface.py
    backend/.venv/bin/python scripts/ops/upgrade_surface.py --json
    backend/.venv/bin/python scripts/ops/upgrade_surface.py --baseline <新上游 commit>

退出码：0 = 无未登记官方改动；1 = 有未登记改动或清单路径缺失。
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = ROOT / "docs" / "upgrade-manifest.yaml"

# 官方源码面：这些路径下的 tracked 文件被修改时，必须在 core_patches 登记。
CORE_GLOBS = (
    "backend/app/**",
    "frontend/src/**",
    "scripts/**",
    "docs/scripts/**",
)

# 测试文件随功能一起改，冲突是机械的；不要求逐项登记。
TEST_GLOBS = (
    "backend/tests/**",
    "frontend/src/**/*.test.*",
    "frontend/src/**/__tests__/**",
)

# 二开源码目录：官方升级不会碰，里面的新增/修改都不应算作 core_patches。
CUSTOM_GLOBS = (
    "backend/app/custom/**",
    "frontend/src/custom/**",
)

def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _is_core(path: str) -> bool:
    # 只按官方源码面判断；backend/tests、frontend/**/*.test.*、docs/** 不在
    # CORE_GLOBS 内，因此不会被要求登记。docs/scripts/** 是工具源码，必须登记。
    # custom/ 是二开目录（自动发现），不属于官方冲突面。
    return (
        _matches(path, CORE_GLOBS)
        and not _matches(path, TEST_GLOBS)
        and not _matches(path, CUSTOM_GLOBS)
    )


def _load_manifest(path: Path) -> dict:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - 运行环境缺依赖时给可操作提示
        raise SystemExit(
            "缺少 PyYAML；请用 backend/.venv/bin/python 运行本脚本"
        ) from exc
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise SystemExit(f"清单格式不支持: {path}")
    return payload


def _changed_paths(baseline: str) -> dict[str, str]:
    """返回 {path: status}；status 取 M/A/D/R 首字母。"""
    changed: dict[str, str] = {}
    for line in _git("diff", "--name-status", baseline, "--").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0][0]
        if status == "R" and len(parts) >= 3:
            changed[parts[2]] = "R"
        elif len(parts) >= 2:
            changed[parts[1]] = status
    for line in _git("ls-files", "--others", "--exclude-standard").splitlines():
        path = line.strip()
        if path:
            changed.setdefault(path, "?")
    return changed


def _exists_in(baseline: str, path: str) -> bool:
    """path 在该 commit 里是否存在。

    没有这一步时，`A`（相对 baseline 新增）会被一律当成「官方文件被改」，
    于是本地独占目录（scripts/ops、scripts/trading、plugins/stocksdk …）
    会把审计刷成几十条假 FAIL。真正的判据是「上游此刻有没有这个文件」。
    """
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{baseline}:{path}"],
        cwd=ROOT,
        capture_output=True,
    )
    return result.returncode == 0


def _is_mode_only(baseline: str, path: str) -> bool:
    """相对 baseline 只有权限位变化（本地整树 755 vs 上游 644）。

    只对 baseline 里已存在的文件成立：新增文件在 `--numstat` 里也是 "0 0"，
    但那是「新增空文件」而不是「改权限」，不能据此跳过。
    """
    if not _exists_in(baseline, path):
        return False
    numstat = _git("diff", "--numstat", baseline, "--", path).strip()
    if not numstat:
        return False
    parts = numstat.split("\t")
    if len(parts) < 2:
        return False
    return parts[0] in {"0", "-"} and parts[1] in {"0", "-"}


def audit(manifest: dict, baseline: str) -> dict:
    core = {entry["path"]: entry for entry in manifest.get("core_patches", [])}
    new_modules = {entry["path"]: entry for entry in manifest.get("new_modules", [])}
    changed = _changed_paths(baseline)

    failures: list[str] = []
    warnings: list[str] = []

    # 官方冲突面 = 上游已有、且我们改了内容。分三类排除：
    #   1. 只有权限位差异 → 与内容无关，不要求登记；
    #   2. 相对 baseline 新增、且上游此刻没有这个文件 → 本地新增，归 new_modules；
    #   3. 相对 baseline 新增、但上游已有 → 合并带入的官方实现，本地未分叉。
    modified_core: dict[str, str] = {}
    local_new_core: set[str] = set()
    for path, status in changed.items():
        if not _is_core(path):
            continue
        if status in {"M", "A", "R"} and _is_mode_only(baseline, path):
            continue
        if status in {"A", "?"} and not _exists_in(baseline, path):
            local_new_core.add(path)
            continue
        if status in {"M", "A", "D", "R"}:
            modified_core[path] = status

    untracked_core = {
        path: status for path, status in changed.items()
        if status == "?" and _is_core(path)
    }

    for path, status in sorted(modified_core.items()):
        # new_modules 是已声明的本地独占文件；它们出现在 baseline 里只说明
        # baseline 已经是合并后的提交，不该再要求登记进 core_patches。
        if path in new_modules:
            continue
        if path not in core:
            failures.append(
                f"官方文件被修改但未登记 core_patches: {path} ({status})"
            )
    for path in sorted(untracked_core):
        if path not in new_modules:
            warnings.append(f"新增文件未登记 new_modules（不影响合并，但清单不完整）: {path}")

    # 「条目与 baseline 无差异」只在对照**外部上游**时才是信号（说明上游把这个
    # 分叉吸收了）。当 baseline 是我们自己的祖先提交时，每条登记项本来就该无
    # 差异 —— 逐条报 WARN 只会用 66 条噪音淹没真正的 FAIL。
    baseline_sha = _git("rev-parse", baseline).strip()
    head_sha = _git("rev-parse", "HEAD").strip()
    baseline_is_own_ancestor = baseline_sha == head_sha or subprocess.run(
        ["git", "merge-base", "--is-ancestor", baseline_sha, head_sha],
        cwd=ROOT,
        capture_output=True,
    ).returncode == 0
    stale_entries: list[str] = []
    for path in sorted(core):
        if not (ROOT / path).exists():
            failures.append(f"清单登记的官方文件不存在: {path}")
        elif path not in modified_core:
            stale_entries.append(path)
    if stale_entries and not baseline_is_own_ancestor:
        for path in stale_entries:
            warnings.append(
                f"清单条目与 baseline 无差异（上游可能已吸收，或 baseline 已更新）: {path}"
            )
    elif stale_entries:
        warnings.append(
            f"baseline 是本仓库祖先提交，{len(stale_entries)} 条 core_patches 相对它无差异属预期；"
            "对照上游请用 --baseline <上游 commit>"
        )
    for path in sorted(new_modules):
        if not (ROOT / path).exists():
            failures.append(f"清单登记的新增模块不存在: {path}")

    # baseline 是「上一次升级落地的上游 tag」，HEAD 在它之后有本地二开提交是常态，
    # 所以「HEAD != baseline」本身不是问题。真正该提醒的是**基线落后于上游**：
    # baseline 不在 HEAD 的祖先链上，说明清单基线已被改写/不是这个分支的历史。
    head = _git("rev-parse", "HEAD").strip()
    declared = str((manifest.get("baseline") or {}).get("commit", ""))
    if declared and declared != head:
        declared_on_branch = subprocess.run(
            ["git", "merge-base", "--is-ancestor", declared, head],
            cwd=ROOT,
            capture_output=True,
        ).returncode == 0
        if not declared_on_branch:
            warnings.append(
                f"清单 baseline {declared[:12]} 不在 HEAD {head[:12]} 的祖先链上；"
                "要么清单基线写错了，要么换了分支，请核对后再升级"
            )

    return {
        "baseline": baseline,
        "head": head,
        "modified_core": len(modified_core),
        "local_new_core": len(local_new_core),
        "baseline_is_own_ancestor": baseline_is_own_ancestor,
        "declared_core": len(core),
        "new_modules": len(new_modules),
        "failures": failures,
        "warnings": warnings,
    }


def _print_text(result: dict) -> None:
    print(f"baseline: {result['baseline']}")
    print(
        f"官方文件修改: {result['modified_core']}  "
        f"本地新增: {result.get('local_new_core', 0)}  "
        f"清单登记: {result['declared_core']}  "
        f"新增模块: {result['new_modules']}"
    )
    for message in result["failures"]:
        print(f"[FAIL] {message}")
    for message in result["warnings"]:
        print(f"[WARN] {message}")
    if not result["failures"]:
        print("OK: 所有官方文件改动都已登记，升级冲突面完整。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="上游升级冲突面审计")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--baseline", help="覆盖清单里的 baseline commit")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    manifest = _load_manifest(args.manifest)
    baseline = args.baseline or str((manifest.get("baseline") or {}).get("commit", "HEAD"))
    result = audit(manifest, baseline)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_text(result)
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
