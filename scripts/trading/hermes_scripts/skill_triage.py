#!/usr/bin/env python3
"""
Skill 分层体检 — 基于内容分层标准(2026-09-10 定稿,见 skill-library-governance)
=====================================================================
检测项:
1. frontmatter 完整性(name/description 缺失 = skill 无法加载)
2. 行数 >500 = 超限,>300 = WARN(决策层篇幅硬线)
3. description 长度 >120 字符 = 冗长(极简标准:只答"做什么+何时调用")
4. 负向触发缺失(正文无 不要/禁止/绝不/勿/never/do not 等禁用条件)
5. 说明书式代码块(最长连续代码块 >15 行,疑似固定流水线该进 scripts/)
6. allowed-tools 声明(统计项:敏感操作 skill 应有,普通 skill 不需要)

用法: python3 skill_triage.py [--out <报告路径>]
输出: 摘要打 stdout,完整报告落盘(md)。
"""
import os
import re
import sys
from datetime import date
from pathlib import Path

SKILLS_DIR = Path(os.path.expanduser("~/.hermes/skills"))
OUT_DEFAULT = Path(os.path.expanduser(f"~/.hermes/logs/skill_triage_{date.today().isoformat()}.md"))

NEG_PAT = re.compile(r"不要|禁止|绝不|切勿|勿|禁用|never|do not|avoid|don't", re.I)
FM_RE = re.compile(r"^---\n(.*?)\n---", re.S)
CODE_BLOCK_RE = re.compile(r"```.*?\n(.*?)```", re.S)


def parse_frontmatter(text):
    m = FM_RE.match(text)
    if not m:
        return {}
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            fm[k.strip()] = v.strip()
    return fm


def max_code_block(text):
    blocks = CODE_BLOCK_RE.findall(text)
    return max((len(b.splitlines()) for b in blocks), default=0)


def main():
    out_path = OUT_DEFAULT
    if "--out" in sys.argv:
        out_path = Path(sys.argv[sys.argv.index("--out") + 1])

    rows = []
    for f in sorted(SKILLS_DIR.rglob("SKILL.md")):
        rel = str(f.relative_to(SKILLS_DIR))
        is_archive = ".archive" in rel
        text = f.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        n = len(lines)
        fm = parse_frontmatter(text)
        desc = fm.get("description", "")
        has_name = bool(fm.get("name"))
        has_allowed = "allowed-tools" in fm
        has_neg = bool(NEG_PAT.search(text))
        maxblock = max_code_block(text)
        tok_est = len(text) // 4
        issues = []
        if not has_name or not desc:
            issues.append("frontmatter缺失")
        if n > 500:
            issues.append(f"超限{n}行")
        elif n > 300:
            issues.append(f">300行WARN")
        if len(desc) > 120:
            issues.append(f"description{len(desc)}字符")
        if not has_neg:
            issues.append("缺负向触发")
        if maxblock > 15:
            issues.append(f"说明书式代码块{maxblock}行")
        rows.append({
            "rel": rel, "archive": is_archive, "lines": n, "tok": tok_est,
            "desc_len": len(desc), "has_name": has_name, "has_neg": has_neg,
            "has_allowed": has_allowed, "maxblock": maxblock, "issues": issues,
        })

    active = [r for r in rows if not r["archive"]]
    archived = [r for r in rows if r["archive"]]
    n_total = len(rows)
    n_active = len(active)
    n_issue = sum(1 for r in active if r["issues"])
    n_issue_all = sum(1 for r in rows if r["issues"])
    n_allowed = sum(1 for r in active if r["has_allowed"])
    n_neg = sum(1 for r in active if r["has_neg"])

    # 按行数排序出 Top
    active_sorted = sorted(active, key=lambda r: -r["lines"])

    lines = []
    lines.append(f"# Skill 分层体检报告 {date.today().isoformat()}")
    lines.append("")
    lines.append(f"- 全库 SKILL.md: {n_total} 个(活跃 {n_active} / 归档 {len(archived)})")
    lines.append(f"- 活跃区有问题的: {n_issue}/{n_active}")
    lines.append(f"- 含负向触发: {n_neg}/{n_active}  |  声明 allowed-tools: {n_allowed}/{n_active}")
    lines.append("")
    lines.append("## 活跃区问题明细(按行数降序)")
    lines.append("")
    lines.append("| Skill | 行数 | ~tok | desc字符 | 问题 |")
    lines.append("|-------|------|------|----------|------|")
    for r in active_sorted:
        if r["issues"]:
            lines.append(f"| {r['rel']} | {r['lines']} | {r['tok']} | {r['desc_len']} | {'; '.join(r['issues'])} |")
    lines.append("")
    lines.append("## 活跃区 Top10 最重")
    lines.append("")
    lines.append("| Skill | 行数 | ~tok | desc | 负向 | allowed |")
    lines.append("|-------|------|------|------|------|---------|")
    for r in active_sorted[:10]:
        lines.append(f"| {r['rel']} | {r['lines']} | {r['tok']} | {r['desc_len']} | {'✓' if r['has_neg'] else '✗'} | {'✓' if r['has_allowed'] else '—'} |")
    lines.append("")
    lines.append("## 归档区超限(豁免,仅记录)")
    lines.append("")
    for r in archived:
        if r["issues"]:
            lines.append(f"- {r['rel']}: {r['lines']} 行,{'; '.join(r['issues'])}")
    lines.append("")

    report = "\n".join(lines)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")

    print(f"✅ 全库 {n_total} 个 SKILL.md(活跃 {n_active},归档 {len(archived)})")
    print(f"⚠️  活跃区有问题 {n_issue} 个(缺负向触发 {n_active - n_neg} 个,allowed-tools 声明 {n_allowed} 个)")
    if n_issue:
        print("Top 问题项:")
        for r in active_sorted:
            if r["issues"]:
                print(f"  - {r['rel']} ({r['lines']}行): {'; '.join(r['issues'])}")
    print(f"📄 完整报告: {out_path}")


if __name__ == "__main__":
    main()
