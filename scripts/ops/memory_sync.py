#!/usr/bin/env python3
"""用户级记忆跨端体检（memory cross-check / 只读）。

解决的问题
----------
用户级长期记忆目前存在两份，互不共享（插件设计上把两者解耦）：

  1) ~/.deepseek-harness/MEMORY.md   —— 本插件（dsh-memory-palace）注入给 agent 的
  2) ~/.workbuddy/MEMORY.md          —— WorkBuddy 桌面版读取的用户级记忆

后果：写在 A 里的偏好，B 侧的 agent 看不到。2026-10-23 实测两份**零重复、完全互补**
（DSH 6 条讲「怎么做事」，WB 15 条讲「环境与偏好」），其中「少用图表/语气正式/小鹤双拼」
只在 WB 侧，导致 agent 输出形式长期靠猜。

本脚本做什么
------------
只读。扫描两份文件，按主题归类后报告：缺失 / 矛盾 / 陈旧 / 体积。
**绝不修改任何文件** —— 与 memory_audit.py 同一设计红线（修复动作留给人或上层 agent）。

用法
----
  backend/.venv/bin/python scripts/ops/memory_sync.py           # 人类可读
  backend/.venv/bin/python scripts/ops/memory_sync.py --json    # 机器可读
  backend/.venv/bin/python scripts/ops/memory_sync.py --strict  # 有 FAIL 时退出码 1

退出码：0 正常（--strict 下无 FAIL）；1 --strict 且有 FAIL；2 环境错误。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))

# 两份待对比的用户级记忆
SOURCES = {
    "dsh": HOME / ".deepseek-harness" / "MEMORY.md",
    "wb": HOME / ".workbuddy" / "MEMORY.md",
}

# 插件默认注入预算（userBudgetChars，见 dsh-memory-palace/lib/index.js）
# 超限会被「E 投影」截断 = 尾部记忆直接失效，属于静默故障，必须报出来。
DSH_USER_BUDGET = 8000
# WB 侧无插件预算约束，但过肥同样是问题；给个经验上限
WB_SOFT_BUDGET = 8000

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
TAG = {PASS: "[OK]  ", WARN: "[WARN]", FAIL: "[FAIL]"}

# ── L1 机械检测维度（照 ~/.hermes/scripts/memory_skill_audit.py 的思路）──
# 设计原则与 Hermes 一致：只读、无 LLM、无问题则 stdout 空（no_agent 静默）。
P1, P2, P3 = "P1", "P2", "P3"

# 记忆单文件软/硬阈值（字符）
MEM_SOFT_CHARS = 6000
MEM_HARD_CHARS = 9000
# 日志超过 N 天未更新 → 低频陈旧素材
STALE_LOG_DAYS = 120
# 极短日志视为会话噪声
BREVITY_CHARS = 200

# 失效路径/地址词典。命中只是「疑似」，最终判定交 L2 agent 或人确认。
PATH_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"/vol1/1000/appdata/tsp", "NAS 上 TSP 旧部署目录（现为回滚副本，非真源）"),
    (r"10\.10\.10\.10:8888", "NAS 上的 TSP 旧地址（现役 10.10.10.3:8888）"),
    (r"projects/trading(?!/agents)", "已并入 TSP 的旧 trading 项目路径"),
    (r"/Volumes/[A-Za-z0-9_\-]+", "挂载点路径（临时外接盘，迁移后失效）"),
    (r"/tmp/\S+", "本机 /tmp 临时路径（跨调用即消失）"),
    (r"localhost:3018|127\.0\.0\.1:3018", "上游文档示例端口 3018（本实例 8888）"),
)

# 条目自称已废弃 → 可清理的墓碑
DEAD_MARKERS: tuple[str, ...] = (
    "已彻底废弃", "已废弃", "已下架", "已删除", "已移除",
    "不再使用", "已停用", "已退役", "已失效", "已作废",
)

# 历史语境豁免：含这些词说明是在讲「当时」，不该判为陈旧
HISTORY_WORDS = re.compile(r"曾|历史|此前|之前|当时|一度|旧版|回滚副本|留档|存档|旧记忆|作废")

# ── 主题词表 ───────────────────────────────────────────────────────────
# 用途：判断「某主题是否已在某份文件里被表达」。
# 保守起见每个主题给多个同义词；命中任一即认为该主题已覆盖。
TOPICS: dict[str, tuple[str, ...]] = {
    "输出形式": ("表格", "emoji", "可视化", "画图", "SVG", "图表达"),
    "语气风格": ("语气", "正式", "口语", "俏皮"),
    "输入法": ("双拼", "输入法", "Rime", "鼠须管", "Squirrel"),
    "本机硬件": ("黑苹果", "OpenCore", "LENOVO", "i5-7200U", "i7"),
    "token 敏感": ("token", "dump", "上下文"),
    "交易背景": ("S10", "溢价", "同花顺", "ETF"),
    "存储运维": ("btrfs", "超分", "PVE", "NAS", "群晖"),
    "沟通偏好": ("结论先行", "极简", "风险", "信任"),
    "做事方式": ("小改动", "备份", "回退", "查证"),
    "纠错态度": ("以用户为准", "重新核实", "冲突"),
}

# 已知陈旧标记：值变了但文本还在，命中即提示人工确认。
# 刻意只放「高置信、确实指代具体易变值」的模式，避免把历史坑误报成陈旧。
STALE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"localhost:3018|127\.0\.0\.1:3018", "上游示例端口 3018（本实例是 8888）"),
    (r"/vol1/1000/appdata", "NAS 旧路径（已迁移到 .3）"),
    (r"projects/trading(?![-/])", "已删除的 trading 目录"),
    (r"WorkBuddy.*定时任务.*(?:ACTIVE|运行中)", "WorkBuddy 定时任务已于 2026-10-20 全部下线"),
)


def read_entries(path: Path) -> tuple[str, list[str]]:
    """读文件 → (全文, 条目列表)。条目 = 以 '- ' 开头的行（去掉前缀与多余空白）。"""
    if not path.exists():
        return "", []
    text = path.read_text(encoding="utf-8")
    entries = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("- "):
            entries.append(re.sub(r"\s+", " ", s[2:]).strip())
    return text, entries


def topics_in(text: str) -> set[str]:
    """该文件表达了哪些主题。"""
    return {t for t, kws in TOPICS.items() if any(k in text for k in kws)}


def find_stale(text: str) -> list[str]:
    hits = []
    for pat, why in STALE_PATTERNS:
        if re.search(pat, text):
            hits.append(why)
    return hits


# ── L1 机械检测：项目级记忆 + 日志 ────────────────────────────────────
REPO_ROOT = Path(__file__).resolve().parents[2]
BUDDY_MEM_DIRS = (".workbuddy/memory", ".codebuddy/memory", ".deepseek-harness/memory")

# DSH 技能根（按 @deepseek-ai/dsh-skill-filesystem 的 rank 顺序）。
# 项目级 Rank 100 = .dsh/skills，Rank 200 = .agents/skills；用户级在 ~ 下，不在此扫。
SKILL_ROOTS = (".dsh/skills", ".agents/skills")

# 技能体积阈值（估算 token = 字节 / 4.7，中文为主时偏保守）
SKILL_HARD_TOKENS = 3000     # 超过必拆（catalog 只放 description，正文按需加载，但单次载入会爆上下文）
SKILL_SOFT_TOKENS = 2000     # 超过关注
# frontmatter 缺 name/description 的技能会被 DSH **静默忽略**（只打 warn 日志），必须报出来
SKILL_REQUIRED_FIELDS = ("name", "description")
# catalog 渲染时 description 的截断上限（DSH tool-skill 的 catalogDescriptionMaxLength 默认值）
SKILL_DESC_MAX_CHARS = 500

# 绝对路径识别：以 / 或 ~/ 开头的一串非空白；用于校验技能里引用的路径是否还存在
_ABS_PATH_RX = re.compile(r"(?:~|/Users|/opt|/usr/local|/tmp|/etc|/var)/[^\s\"'`()\[\],;，。；、）】」]+")


def _scan_one_memory_file(f: Path, rel: str, findings: list[dict]) -> None:
    """对单个记忆文件做体积 / 陈旧路径 / 自称废弃检测。"""
    try:
        txt = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    stem = f.stem
    is_memory = stem.upper() == "MEMORY"

    # A. 体积（仅对 MEMORY.md 有意义；日志本就该短）
    if is_memory:
        n = len(txt)
        if n > MEM_HARD_CHARS:
            findings.append({"level": P1, "file": rel, "kind": "记忆超硬阈值",
                             "detail": f"{n} 字符 > {MEM_HARD_CHARS}，建议重整/拆分"})
        elif n > MEM_SOFT_CHARS:
            findings.append({"level": P2, "file": rel, "kind": "记忆偏大",
                             "detail": f"{n} 字符 > {MEM_SOFT_CHARS}，建议逐章节精简"})

    # B. 日志陈旧度 / 噪声
    if re.match(r"^\d{4}-\d{2}-\d{2}$", stem):
        try:
            d = dt.datetime.strptime(stem, "%Y-%m-%d").date()
        except ValueError:
            d = None
        if d:
            age = (dt.date.today() - d).days
            if len(txt) < BREVITY_CHARS:
                findings.append({"level": P3, "file": rel, "kind": "极短日志",
                                 "detail": f"{len(txt)} 字符（会话噪声，可合并或删）"})
            elif age > STALE_LOG_DAYS:
                findings.append({"level": P3, "file": rel, "kind": "陈旧日志",
                                 "detail": f"{age} 天未更新（>{STALE_LOG_DAYS}），建议归档"})

    # C/D. 逐行扫失效路径与自称废弃
    # 只扫 MEMORY.md：日期日志记录的是「当时」的状态，里面的 /tmp、NAS 旧路径
    # 属正常回溯，扫它只会产出几十条噪声（实测 52 条全在日志里），没人会看。
    if not is_memory:
        return
    base_lvl = P2
    for i, line in enumerate(txt.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        for pat, why in PATH_PATTERNS:
            if re.search(pat, s):
                # 历史语境里提到旧路径属正常溯源，降级
                lvl = P3 if HISTORY_WORDS.search(s) else base_lvl
                findings.append({"level": lvl, "file": f"{rel}:{i}",
                                 "kind": "疑似失效路径", "detail": f"{why} — {s[:90]}"})
                break
        for marker in DEAD_MARKERS:
            if marker in s:
                if HISTORY_WORDS.search(s):
                    continue
                findings.append({"level": base_lvl, "file": f"{rel}:{i}",
                                 "kind": "自称已废弃", "detail": s[:110]})
                break


def scan_project_memories() -> list[dict]:
    """扫本仓库的项目级记忆与日志。返回 findings 列表（只读，不改任何文件）。

    与 Hermes 的 memory_skill_audit 分工：那边管 ~/.hermes/skills 与跨项目镜像，
    这里只管 TSP 本仓库，且额外覆盖「事实层与决策层是否重复」这一新维度。
    """
    findings: list[dict] = []
    for mdir in BUDDY_MEM_DIRS:
        d = REPO_ROOT / mdir
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name.startswith("._"):
                continue
            _scan_one_memory_file(f, f"{mdir}/{f.name}", findings)

    # E. 事实层/决策层是否重复：AGENTS.md 与 MEMORY.md 内容重叠
    agents_md = REPO_ROOT / "AGENTS.md"
    mem_md = REPO_ROOT / ".workbuddy" / "memory" / "MEMORY.md"
    if agents_md.is_file() and mem_md.is_file():
        try:
            a = agents_md.read_text(encoding="utf-8")
            m = mem_md.read_text(encoding="utf-8")
        except OSError:
            a = m = ""
        if a and m:
            # 抽两边长度 >=12 的行（去重后求交集），重叠说明事实被写了两份
            la = {ln.strip() for ln in a.splitlines() if len(ln.strip()) >= 12}
            lm = {ln.strip() for ln in m.splitlines() if len(ln.strip()) >= 12}
            dup = la & lm
            if dup:
                findings.append({"level": P2, "file": "AGENTS.md ↔ MEMORY.md",
                                 "kind": "事实重复",
                                 "detail": f"{len(dup)} 行内容重复（事实层应进 AGENTS.md，"
                                           f"决策层应进 MEMORY.md，重复会双倍占注入预算）"})

    # F. 指引文档存活：AGENTS.md 里引用的 docs/ 文件是否真的存在
    if agents_md.is_file():
        try:
            txt = agents_md.read_text(encoding="utf-8")
        except OSError:
            txt = ""
        for m in re.finditer(r"\]\((docs/[^)#]+|CONTRIBUTING\.md)\)", txt):
            target = REPO_ROOT / m.group(1)
            if not target.exists():
                findings.append({"level": P1, "file": "AGENTS.md",
                                 "kind": "指引文档缺失",
                                 "detail": f"引用了不存在的 {m.group(1)}（agent 会照指引找不到）"})

    findings.extend(scan_project_skills())
    return findings


def _parse_frontmatter(txt: str) -> dict[str, str]:
    """极简 YAML frontmatter 解析（只取顶层 key: value，够用且不为 skill 引入依赖）。"""
    if not txt.startswith("---"):
        return {}
    end = txt.find("\n---", 3)
    if end < 0:
        return {}
    out: dict[str, str] = {}
    for line in txt[3:end].splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line or line.startswith((" ", "\t")):   # 跳过嵌套
            continue
        k, v = line.split(":", 1)
        out[k.strip()] = v.strip().strip("'\"")
    return out


def _skill_md_files(root: Path) -> list[Path]:
    """技能根 → SKILL.md 列表。支持目录 bundle 与平铺 .md；不递归子目录（DSH 语义）。"""
    if not root.is_dir():
        return []
    files: list[Path] = []
    for p in sorted(root.iterdir()):
        if p.name.startswith("."):
            continue
        if p.is_dir() and (p / "SKILL.md").is_file():
            files.append(p / "SKILL.md")
        elif p.is_file() and p.suffix == ".md":
            files.append(p)
    return files


def scan_project_skills() -> list[dict]:
    """项目级技能体检：合法性（会否被静默忽略）/ 体积 / 失效引用。

    为什么必须查 frontmatter：DSH 缺 name 或 description 时 **只打 warn 日志并忽略**，
    技能看起来在目录里，实际从 catalog 消失 —— 静默故障，最难发现。
    """
    findings: list[dict] = []
    seen_names: dict[str, str] = {}

    for rel_root in SKILL_ROOTS:
        root = REPO_ROOT / rel_root
        if not root.is_dir():
            continue
        for f in _skill_md_files(root):
            rel = f"{rel_root}/{f.parent.name if f.name == 'SKILL.md' else f.name}"
            try:
                txt = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                findings.append({"level": P1, "file": rel, "kind": "技能不可读",
                                 "detail": "读取失败，DSH 会静默忽略该技能"})
                continue

            # A. frontmatter 合法性
            fm = _parse_frontmatter(txt)
            missing = [k for k in SKILL_REQUIRED_FIELDS if not fm.get(k)]
            if not fm:
                findings.append({"level": P1, "file": rel, "kind": "技能 frontmatter 缺失",
                                 "detail": "无 YAML frontmatter，DSH 不会注册该技能（静默忽略）"})
            elif missing:
                findings.append({"level": P1, "file": rel, "kind": "技能 frontmatter 不完整",
                                 "detail": f"缺 {'/'.join(missing)}，DSH 不会注册该技能"})
            else:
                nm = fm["name"]
                if f.name == "SKILL.md" and f.parent.name != nm:
                    findings.append({"level": P2, "file": rel, "kind": "技能名与目录名不一致",
                                     "detail": f"目录 {f.parent.name} vs name {nm}（catalog 显示 name）"})
                if nm in seen_names:
                    findings.append({"level": P1, "file": rel, "kind": "技能名重复",
                                     "detail": f"与 {seen_names[nm]} 同名，后注册的会覆盖前者"})
                seen_names[nm] = rel

                # A2. 触发条件必须在 description 里（2026-10-23 查 DSH 源码确认）：
                # catalog 只渲染 description；whenToUse 完全不进模型上下文，只给前端 UI 用。
                # 若触发词只写在 whenToUse，模型看不到 → 必须靠用户记住名字才能用上。
                desc, wtu = fm.get("description", ""), fm.get("whenToUse", "")
                if len(desc) > SKILL_DESC_MAX_CHARS:
                    findings.append({"level": P2, "file": rel, "kind": "技能 description 超长",
                                     "detail": f"{len(desc)} > {SKILL_DESC_MAX_CHARS} 字符，"
                                               f"catalog 会静默截断，尾部触发词丢失"})
                if wtu and len(wtu) >= 40 and len(wtu) > len(desc) * 0.6:
                    findings.append({"level": P1, "file": rel, "kind": "触发条件写错字段",
                                     "detail": f"whenToUse {len(wtu)} 字符 vs description {len(desc)} 字符 —— "
                                               f"whenToUse 不进模型 catalog，触发场景须并入 description"})
                elif wtu and not re.search(r"用|时|当|要|含|trigger|use", desc, re.I):
                    findings.append({"level": P2, "file": rel, "kind": "description 缺触发语",
                                     "detail": "description 未写「什么时候用」，模型只能按名字猜是否加载"})

            # B. 体积（catalog 只占 description，但按需加载正文本该有节制）
            body_bytes = len(txt.encode("utf-8"))
            est_tok = int(body_bytes / 4.7)
            if est_tok > SKILL_HARD_TOKENS:
                findings.append({"level": P2, "file": rel, "kind": "技能偏大",
                                 "detail": f"≈{est_tok} tok > {SKILL_HARD_TOKENS}，建议拆 references/"})
            elif est_tok > SKILL_SOFT_TOKENS:
                findings.append({"level": P3, "file": rel, "kind": "技能偏大",
                                 "detail": f"≈{est_tok} tok > {SKILL_SOFT_TOKENS}，可精简"})

            # C. 失效的绝对路径引用（技能最贵的失效形态：命令照抄会失败）
            bad: list[str] = []
            for raw in set(_ABS_PATH_RX.findall(txt)):
                p = raw.rstrip(".,;:)）】」'\"")
                if len(p.split("/")) < 3:
                    continue
                if not Path(os.path.expanduser(p)).exists():
                    bad.append(p)
            if bad:
                findings.append({"level": P2, "file": rel, "kind": "技能引用失效路径",
                                 "detail": f"{len(bad)} 处不存在：{', '.join(sorted(bad)[:3])}"})

            # D. 技能里写死易变值（应改为引用 docs/agent-facts.yaml 的 key）
            for pat, why in PATH_PATTERNS:
                if re.search(pat, txt):
                    findings.append({"level": P3, "file": rel, "kind": "技能含易变事实",
                                     "detail": f"{why}（易变值应引用 agent-facts.yaml 的 key）"})
                    break

    return findings


def analyze() -> dict:
    now = dt.datetime.now().astimezone()
    result: dict = {
        "checked_at": now.isoformat(timespec="seconds"),
        "sources": {},
        "topics": {},
        "issues": [],
    }

    texts: dict[str, str] = {}
    for name, path in SOURCES.items():
        text, entries = read_entries(path)
        texts[name] = text
        bytes_len = len(text.encode("utf-8"))
        result["sources"][name] = {
            "path": str(path),
            "exists": path.exists(),
            "bytes": bytes_len,
            "entries": len(entries),
            "chars": len(text),
            "mtime": dt.datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
            if path.exists() else None,
        }

    # 主题覆盖矩阵
    cov = {name: topics_in(t) for name, t in texts.items()}
    for topic in TOPICS:
        have = [n for n in SOURCES if topic in cov[n]]
        result["topics"][topic] = have
        if len(have) == 1:
            missing = "wb" if have[0] == "dsh" else "dsh"
            result["issues"].append({
                "level": WARN,
                "kind": "topic_gap",
                "topic": topic,
                "detail": f"主题「{topic}」只在 {have[0]} 侧，{missing} 侧 agent 看不到",
            })
        elif not have:
            result["issues"].append({
                "level": WARN,
                "kind": "topic_absent",
                "topic": topic,
                "detail": f"主题「{topic}」两份都没有",
            })

    # 体积
    b = result["sources"]["dsh"]["bytes"]
    if b > DSH_USER_BUDGET:
        result["issues"].append({
            "level": FAIL, "kind": "budget",
            "detail": f"DSH 用户级 MEMORY.md {b}B > 注入预算 {DSH_USER_BUDGET}B，"
                      f"超出部分会被静默截断（尾部记忆直接失效）",
        })
    elif b > DSH_USER_BUDGET * 0.85:
        result["issues"].append({
            "level": WARN, "kind": "budget",
            "detail": f"DSH 用户级 MEMORY.md {b}B 已接近预算 {DSH_USER_BUDGET}B（85%+）",
        })
    wb_b = result["sources"]["wb"]["bytes"]
    if wb_b > WB_SOFT_BUDGET:
        result["issues"].append({
            "level": WARN, "kind": "budget",
            "detail": f"WB 用户级 MEMORY.md {wb_b}B 偏肥（经验上限 {WB_SOFT_BUDGET}B）",
        })

    # 陈旧标记
    for name, text in texts.items():
        for why in find_stale(text):
            result["issues"].append({
                "level": WARN, "kind": "stale", "source": name,
                "detail": f"{name} 侧疑似陈旧：{why}",
            })

    # 文件缺失
    for name, meta in result["sources"].items():
        if not meta["exists"]:
            result["issues"].append({
                "level": FAIL, "kind": "missing",
                "detail": f"{name} 侧文件不存在：{meta['path']}",
            })
        elif meta["entries"] == 0:
            result["issues"].append({
                "level": WARN, "kind": "empty",
                "detail": f"{name} 侧文件无 '- ' 条目：{meta['path']}",
            })

    # ── L1 机械层: 项目级记忆 + 日志（照 Hermes memory_skill_audit 维度）──
    result["l1"] = scan_project_memories()

    fails = sum(1 for i in result["issues"] if i["level"] == FAIL)
    warns = sum(1 for i in result["issues"] if i["level"] == WARN)
    result["summary"] = {"FAIL": fails, "WARN": warns, "PASS": PASS if not fails else FAIL}
    return result


def render(result: dict) -> str:
    out: list[str] = []
    out.append("用户级记忆跨端体检 (只读, 不修改任何文件)")
    out.append(f"检查时间: {result['checked_at']}")
    out.append("")
    out.append("── 文件状态 ─────────────────────────────────────────────")
    for name, m in result["sources"].items():
        label = "dsh-memory-palace 注入" if name == "dsh" else "WorkBuddy 桌面版"
        state = "存在" if m["exists"] else "缺失"
        out.append(f"  {name:4s} {label:22s} {state}  {m['bytes']:>5}B  {m['entries']:>2d} 条  {m['mtime'] or '-'}")
        out.append(f"       {m['path']}")
    out.append("")
    out.append("── 主题覆盖 (两侧是否都能看到) ─────────────────────────")
    for topic, have in result["topics"].items():
        if len(have) == 2:
            mark = "[双侧]"
        elif have:
            mark = f"[仅{have[0]}]"
        else:
            mark = "[ 无 ]"
        out.append(f"  {mark} {topic}")
    out.append("")
    out.append("── L1 机械检测: 项目级记忆 + 日志 ───────────────────────")
    l1 = result.get("l1") or []
    if not l1:
        out.append("  [OK]   无问题")
    else:
        for p in (P1, P2, P3):
            grp = [x for x in l1 if x["level"] == p]
            if not grp:
                continue
            out.append(f"  {p} ({len(grp)})")
            for x in grp[:12]:
                out.append(f"    - {x['file']}  [{x['kind']}] {x['detail']}")
            if len(grp) > 12:
                out.append(f"    … 另有 {len(grp) - 12} 条同类")
    out.append("")
    out.append("── 问题 ───────────────────────────────────────────────")
    if not result["issues"]:
        out.append("  [OK]   无问题")
    for it in result["issues"]:
        out.append(f"  {TAG[it['level']]} {it['detail']}")
    out.append("")
    s = result["summary"]
    l1_counts = {p: sum(1 for x in l1 if x["level"] == p) for p in (P1, P2, P3)}
    out.append(f"汇总: FAIL {s['FAIL']} / WARN {s['WARN']} ｜ "
               f"L1: P1 {l1_counts[P1]} / P2 {l1_counts[P2]} / P3 {l1_counts[P3]}")
    out.append("提示: 本工具只读。L1 出清单 → L2 语义复核 → 人工确认后落笔。")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description="用户级记忆跨端体检（只读）")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--strict", action="store_true", help="有 FAIL 时退出码 1")
    args = ap.parse_args()

    try:
        result = analyze()
    except Exception as e:  # noqa: BLE001
        print(f"体检失败: {e}", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else render(result))
    if args.strict and result["summary"]["FAIL"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
