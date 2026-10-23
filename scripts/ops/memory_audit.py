#!/usr/bin/env python3
"""Agent 记忆与技能体检（memory / skill hygiene audit）。

解决的问题：
  1) 记忆老化 —— 记忆里写的路径/端口/数量已经不存在或不匹配；
  2) 前后不一致 —— 同一事实在多个 agent 的记忆里取值不同。

用法：
  backend/.venv/bin/python scripts/ops/memory_audit.py              # 全量体检
  backend/.venv/bin/python scripts/ops/memory_audit.py --only tsp   # 只看某个 agent
  backend/.venv/bin/python scripts/ops/memory_audit.py --json       # 机器可读

规则源：docs/agent-facts.yaml（事实注册表 + 失效标记 + 各 agent 边界）
退出码：0 全部通过；1 存在 FAIL；2 配置/环境错误。

设计原则：只读。绝不修改任何记忆或技能文件，修复动作永远留给人或上层 agent。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    print("需要 pyyaml：backend/.venv/bin/pip install pyyaml", file=sys.stderr)
    sys.exit(2)

REPO = Path(__file__).resolve().parents[2]
CONFIG = REPO / "docs" / "agent-facts.yaml"

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
TAG = {PASS: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}


class Report:
    def __init__(self) -> None:
        self.items: list[dict] = []

    def add(self, section: str, level: str, title: str, detail: str = "") -> None:
        self.items.append({"section": section, "level": level, "title": title, "detail": detail})

    def level_of(self, section: str) -> str:
        levels = [i["level"] for i in self.items if i["section"] == section]
        if FAIL in levels:
            return FAIL
        if WARN in levels:
            return WARN
        return PASS

    def failures(self) -> list[dict]:
        return [i for i in self.items if i["level"] == FAIL]

    def render(self) -> str:
        out: list[str] = []
        sections = []
        for i in self.items:
            if i["section"] not in sections:
                sections.append(i["section"])
        for s in sections:
            out.append("")
            out.append(f"── {s} " + "─" * max(4, 56 - len(s)))
            for i in self.items:
                if i["section"] != s:
                    continue
                line = f"{TAG[i['level']]} {i['title']}"
                if i["detail"]:
                    line += f"\n         {i['detail']}"
                out.append(line)
        return "\n".join(out)


# ─────────────────────────── 探针 ───────────────────────────

def probe_http(value: str) -> tuple[str, str]:
    try:
        req = urllib.request.Request(value, method="GET")
        with urllib.request.urlopen(req, timeout=6) as r:
            code = r.status
        return (PASS, f"HTTP {code}") if code < 400 else (FAIL, f"HTTP {code}")
    except urllib.error.HTTPError as e:
        # 4xx 也可能是"服务活着但要鉴权"，算 WARN
        return (WARN if e.code in (401, 403) else FAIL, f"HTTP {e.code}")
    except Exception as e:  # noqa: BLE001
        return FAIL, f"不可达: {type(e).__name__}"


def probe_tcp(host: str, port: int) -> tuple[str, str]:
    try:
        with socket.create_connection((host, port), timeout=5):
            return PASS, f"{host}:{port} 可连"
    except Exception as e:  # noqa: BLE001
        return FAIL, f"{host}:{port} 不可连 ({type(e).__name__})"


def probe_path(value: str) -> tuple[str, str]:
    p = Path(os.path.expanduser(value))
    if p.exists():
        return PASS, "路径存在"
    return FAIL, "路径不存在"


def probe_launchctl(label: str) -> tuple[str, str]:
    try:
        r = subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as e:  # noqa: BLE001
        return WARN, f"无法执行 launchctl: {type(e).__name__}"
    if r.returncode == 0 and "state = running" in r.stdout:
        return PASS, "服务 running"
    if r.returncode == 0:
        state = re.search(r"state = (\w+)", r.stdout)
        return WARN, f"服务已注册但 state={state.group(1) if state else '未知'}"
    return FAIL, "launchd 中查不到该服务"


def probe_command(cmd: str, expected) -> tuple[str, str]:
    try:
        r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=25)
    except Exception as e:  # noqa: BLE001
        return FAIL, f"命令执行失败: {type(e).__name__}"
    raw = (r.stdout or "").strip().splitlines()
    got: object = raw[-1].strip() if raw else ""
    if isinstance(expected, int):
        try:
            got = int(str(got))
        except ValueError:
            return FAIL, f"命令未返回整数: {got[:60]!r}"
    if got == expected:
        return PASS, f"实测 {got} == 注册值 {expected}"
    return FAIL, f"实测 {got} != 注册值 {expected}"


def run_fact(key: str, spec: dict) -> tuple[str, str]:
    probe = spec.get("probe", "none")
    value = spec.get("value")
    if probe == "none":
        return PASS, f"无探针（仅靠失效标记兜底）: {value}"
    if probe == "http":
        return probe_http(str(value))
    if probe == "tcp":
        host, _, port = str(value).rpartition(":")
        return probe_tcp(host, int(port))
    if probe == "tcp_port":
        host = str(value)
        port = int(spec.get("port", 22))
        return probe_tcp(host, port)
    if probe == "path":
        return probe_path(str(value))
    if probe == "launchctl":
        return probe_launchctl(str(value))
    if probe == "command":
        return probe_command(str(spec.get("command", "")), value)
    return WARN, f"未知 probe 类型 {probe!r}"


# ─────────────────────── 文本陈旧度扫描 ───────────────────────

PATH_RX = re.compile(r"(?:~|/(?:Users|Volumes|opt|etc|var|home))/[A-Za-z0-9._\-/]{3,}")
SKIP_PATH_RX = re.compile(r"[*{}$]|/\.\.|/\.$|\.\./")
TEXT_EXT = {".md", ".sh", ".py", ".yaml", ".yml", ".json", ".txt"}


def iter_text_files(root: Path, skip_dirs: set[str]) -> list[Path]:
    out: list[Path] = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "__pycache__", *skip_dirs)]
        for fn in fns:
            if Path(fn).suffix.lower() in TEXT_EXT:
                out.append(Path(dp) / fn)
    return out


def scan_text(path: Path, markers: list[dict], exempt_rx: re.Pattern | None = None) -> dict[str, int]:
    hits: dict[str, int] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return hits
    # 上游仓库 URL 里的旧项目名是合法的，扫描前先剔除
    text = re.sub(r"https?://\S*tick-stock-panel\S*", "<upstream-url>", text)
    lines = [
        ln for ln in text.splitlines()
        if not (exempt_rx and exempt_rx.search(ln))
    ]
    body = "\n".join(lines)
    for m in markers:
        c = len(re.findall(m["pattern"], body))
        if c:
            hits[m["pattern"]] = c
    return hits


def missing_paths(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    bad: list[str] = []
    for raw in set(PATH_RX.findall(text)):
        if SKIP_PATH_RX.search(raw):
            continue
        p = raw.rstrip(".,;:)）】」'\"")
        if len(p.split("/")) < 3:
            continue
        if not Path(os.path.expanduser(p)).exists():
            bad.append(p)
    return sorted(bad)


# ─────────────────────────── 主流程 ───────────────────────────

def audit_facts(cfg: dict, rep: Report) -> None:
    facts = cfg.get("facts") or {}
    for key, spec in facts.items():
        level, detail = run_fact(key, spec)
        verified = spec.get("verified_at", "-")
        rep.add("A. 事实注册表探活", level, f"{key} = {spec.get('value')}", f"{detail}（登记于 {verified}）")


def audit_target(name: str, tgt: dict, cfg: dict, rep: Report, markers: list[dict],
                 exempt_rx: re.Pattern | None = None) -> None:
    limits = cfg.get("audit", {}).get("limits", {})
    md_cap = int(limits.get("memory_md_max_bytes", 8000))
    log_cap = int(limits.get("log_max_bytes", 400_000))
    keep_days = int(limits.get("log_retention_days", 30))
    section = f"B. {name} — {tgt.get('desc', '')}"

    # B1 记忆文件：体积 / 陈旧 / 失效路径
    for d in tgt.get("memory_dirs", []):
        mdir = Path(os.path.expanduser(d))
        if not mdir.is_dir():
            rep.add(section, WARN, f"记忆目录不存在: {mdir}")
            continue
        mem = mdir / "MEMORY.md"
        if mem.exists():
            size = mem.stat().st_size
            rep.add(
                section,
                WARN if size > md_cap else PASS,
                f"MEMORY.md 体积 {size} B（上限 {md_cap}）",
                "超限会被注入时截断，等于部分记忆失效" if size > md_cap else "",
            )
        for f in sorted(mdir.glob("*.md")):
            if f.name == "MEMORY.md":
                continue
            age = (dt.date.today() - dt.date.fromtimestamp(f.stat().st_mtime)).days
            if age > keep_days:
                rep.add(section, WARN, f"日志 {f.name} 已 {age} 天未归档（保留 {keep_days} 天）",
                        f"{f.stat().st_size} B，建议摘要进 MEMORY.md 后删除")
            elif f.stat().st_size > log_cap:
                rep.add(section, WARN, f"日志 {f.name} 体积 {f.stat().st_size} B 超过单篇上限")
        hits = scan_text(mem, markers, exempt_rx) if mem.exists() else {}
        for pat, c in hits.items():
            why = next((m["why"] for m in markers if m["pattern"] == pat), "")
            rep.add(section, FAIL, f"MEMORY.md 含失效内容 ×{c}: {pat}", why)

    # B2 技能目录：陈旧引用 / 失效路径
    skip = set(tgt.get("skip_skill_dirs", []))
    for d in tgt.get("skill_dirs", []):
        sdir = Path(os.path.expanduser(d))
        if not sdir.is_dir():
            rep.add(section, WARN, f"技能目录不存在: {sdir}")
            continue
        stale_skills: dict[str, int] = {}
        broken_skills: dict[str, list[str]] = {}
        for s in sorted(sdir.iterdir()):
            if not s.is_dir() or s.name in skip:
                continue
            total = 0
            sample: list[str] = []
            for f in iter_text_files(s, skip):
                total += sum(scan_text(f, markers, exempt_rx).values())
                sample.extend(missing_paths(f))
            if total:
                stale_skills[s.name] = total
            if sample:
                broken_skills[s.name] = sorted(set(sample))
        if stale_skills:
            top = sorted(stale_skills.items(), key=lambda kv: -kv[1])[:6]
            rep.add(section, FAIL, f"{sdir.name} 有 {len(stale_skills)} 个技能含失效引用",
                    "；".join(f"{k}×{v}" for k, v in top))
        else:
            rep.add(section, PASS, f"{sdir.name} 无失效引用")
        if broken_skills:
            worst = max(broken_skills.items(), key=lambda kv: len(kv[1]))
            rep.add(section, WARN, f"{sdir.name} 有 {len(broken_skills)} 个技能引用了不存在的绝对路径",
                    f"例：{worst[0]} → {', '.join(worst[1][:3])}")


def cross_check(cfg: dict, rep: Report) -> None:
    """同一事实在多个 agent 的记忆里是否被重复写成了不同的值。"""
    facts = cfg.get("facts") or {}
    numeric = {k: v["value"] for k, v in facts.items() if isinstance(v.get("value"), int)}
    for tgt in cfg.get("audit", {}).get("targets", []):
        for d in tgt.get("memory_dirs", []):
            mem = Path(os.path.expanduser(d)) / "MEMORY.md"
            if not mem.exists():
                continue
            text = mem.read_text(encoding="utf-8", errors="ignore")
            for key, val in numeric.items():
                for m in re.finditer(rf"{re.escape(key.split('.')[-1])}\D{{0,12}}(\d+)", text):
                    if int(m.group(1)) != val:
                        rep.add("C. 跨 agent 一致性", WARN,
                                f"{tgt['agent']} 记忆疑似复写了 {key}",
                                f"记忆中出现 {m.group(1)}，注册表为 {val}（易变事实应引用而非复制）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="只体检指定 agent")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--config", default=str(CONFIG))
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        print(f"找不到配置 {cfg_path}", file=sys.stderr)
        return 2
    # YAML 语法错误必须显式报出: 直接 safe_load 会抛异常, 整个体检无输出无退出码,
    # 等于静默失效 (2026-10-23 实测: note 里写 Windows 路径 D:\stockdb 未转义即触发)。
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        print(f"[FAIL] 配置文件 YAML 语法错误: {cfg_path}\n  {e}", file=sys.stderr)
        return 2
    if not isinstance(cfg, dict):
        print(f"[FAIL] 配置文件格式错误 (应为映射): {cfg_path}", file=sys.stderr)
        return 2
    markers = cfg.get("stale_markers") or []
    exempt = cfg.get("exempt_line_rx")
    exempt_rx = re.compile(exempt) if exempt else None

    rep = Report()
    audit_facts(cfg, rep)
    targets = cfg.get("audit", {}).get("targets", [])
    for tgt in targets:
        if args.only and tgt.get("agent") != args.only:
            continue
        audit_target(tgt.get("agent", "?"), tgt, cfg, rep, markers, exempt_rx)
    if not args.only:
        cross_check(cfg, rep)

    if args.json:
        print(json.dumps(
            {"generated_at": dt.datetime.now().isoformat(timespec="seconds"),
             "summary": {s: rep.level_of(s) for s in dict.fromkeys(i["section"] for i in rep.items)},
             "items": rep.items},
            ensure_ascii=False, indent=2,
        ))
    else:
        print(f"Agent 记忆/技能体检 @ {dt.datetime.now():%Y-%m-%d %H:%M}")
        print(f"规则源: {cfg_path}")
        print(rep.render())
        n_fail = len(rep.failures())
        print()
        print(f"汇总: FAIL {n_fail} 项 / 共 {len(rep.items)} 项检查")
        if n_fail:
            print("提示: 失效标记命中的内容需人工确认后改写；本工具只报不改。")
    return 1 if rep.failures() else 0


if __name__ == "__main__":
    sys.exit(main())
