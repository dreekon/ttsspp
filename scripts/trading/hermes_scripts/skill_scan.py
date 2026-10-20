#!/usr/bin/env python3
"""
SKILL.md 只读健康检测（monitor gate 用）
=========================================
专供 cron monitor 模式做哈希对比：输出必须稳定（无时间戳、固定排序），
否则每次 tick 都会误判为"变化"导致 agent 每次都跑。

只读：不写任何 SKILL.md、不发飞书卡片、不做 git 提交。
检测项与 cleanup_skills.py 一致，但剥离了"变化/计数"等不稳定输出，
只保留"当前存在哪些问题"这一稳定事实。

输出约定：
- 无问题：输出固定字符串 "NO_ISSUES"（哈希恒定 → 永不触发 agent）
- 有问题：输出排序后的问题清单（问题内容不变 → 哈希恒定 → 只首次/变化时触发）
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()

import os
import re
import sys

sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
import cleanup_skills as cs


def scan() -> list:
    """返回稳定排序的问题清单，每项一行。"""
    issues = []
    disabled = cs.parse_disabled()

    for root, dirs, files in os.walk(cs.SKILLS_DIR):
        for fn in files:
            if fn != "SKILL.md":
                continue
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, cs.SKILLS_DIR)
            parts = rel.split(os.sep)
            cat = parts[0] if parts else ""
            if cat in cs.OFFICIAL_CATEGORIES:
                continue
            skill_name = parts[-2] if len(parts) >= 2 else parts[0]
            if skill_name in disabled:
                continue

            content = cs.read_skill(path)
            if len(content.split("\n")) <= 5:  # 只有 frontmatter
                continue

            # 1. 待规则化（描述性→规则性）
            desc_hits = cs.detect_descriptive_content(content, skill_name)
            if desc_hits:
                issues.append(f"DESC {skill_name} {len(desc_hits)}处待规则化")

            # 2. 过期/被替代 skill
            stale = cs.detect_stale_skill(content, skill_name)
            if stale:
                issues.append(f"STALE {skill_name} {stale}")

            # 3. 超大 skill
            lv, tok = cs.detect_large_skill(content, skill_name)
            if lv:
                issues.append(f"LARGE {skill_name} {lv} {tok/1000:.1f}K")

            # 4. frontmatter 缺失
            if skill_name not in cs.FM_EXEMPT_NAMES and cat not in cs.OFFICIAL_CATEGORIES:
                fm_issue = cs.detect_frontmatter_missing(content, skill_name)
                if fm_issue:
                    issues.append(f"FM {skill_name} {fm_issue}")

    # 5. 跨文件重复（需全量文本）
    all_texts = {}
    for root, dirs, files in os.walk(cs.SKILLS_DIR):
        for fn in files:
            if fn != "SKILL.md":
                continue
            rel = os.path.relpath(os.path.join(root, fn), cs.SKILLS_DIR)
            parts = rel.split(os.sep)
            cat = parts[0] if parts else ""
            if cat in cs.OFFICIAL_CATEGORIES:
                continue
            name = parts[-2] if len(parts) >= 2 else parts[0]
            if name in disabled:
                continue
            all_texts[name] = cs.read_skill(os.path.join(root, fn))

    try:
        dup_lines = cs.detect_cross_dup(all_texts)
        real_dups = [(s, files) for s, files in dup_lines if "外移" not in s]
        for s, files in sorted(real_dups, key=lambda x: x[0])[:10]:
            issues.append(f"DUP [{'/'.join(files)}] {s[:50]}")
    except Exception:
        pass  # 跨文件检测失败不影响其它项

    # 6. 数字口径冲突
    try:
        for name in sorted(all_texts):
            nums = cs.detect_num_conflict(all_texts, name)
            if nums:
                issues.append(f"NUMCONFLICT {name} {nums}")
    except Exception:
        pass

    return sorted(issues)


if __name__ == "__main__":
    issues = scan()
    if not issues:
        print("NO_ISSUES")
    else:
        print("\n".join(issues))
