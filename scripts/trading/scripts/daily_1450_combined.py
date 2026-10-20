#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日 14:50 收盘信号合并版
=========================
合并原 14:50 任务为一份报告：
  1. 【S10 信号】       s10_live_signal.py       （S10池动量排名+溢价提示）
  2. 【大盘/板块复盘】  daily_board_review_v6.py  （大盘全景+板块趋势+新闻+持仓）
  3. 【板块资金流】     ths/ths_hy_moneyflow.py  （同花顺行业资金流Top10）

  ※ 【全市场动量扫描】(market_scan.py) 已于 2026-10-20 移除：
    它依赖 /vol1 的 etf_v7/common.py（NAS 路径，本机不可用），该段长期失败；
    且「ETF 动量扫描」作为独立任务已按决议删除。脚本归档在 scripts/.archive/。

特性：
  - 单个子脚本失败不影响整体（try/except 包每个，失败区输出 ⚠️ 原因）
  - 子脚本并行执行（ThreadPoolExecutor），总耗时≈最慢单个，每个 subprocess timeout=240s
  - 单实例防重：flock 锁，重复触发直接跳过（归档文件只保留最后一份）
  - 报告归档到 ${TSP_HOME}/scripts/trading/news/combined/YYYY-MM-DD.md
  - stdout 输出即 cron 投递内容（no_agent 纯脚本模式），stdout 强制 UTF-8

替换 cron: 7bf23f61bb91 / 784c755334f4 / 8633052571e3（已 pause）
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
import concurrent.futures
import fcntl
import os
import re
import subprocess
import sys
from datetime import datetime
from typing import Optional

# ── 路径 ──
TRADING_SCRIPTS = os.path.expanduser(TSP_HOME + "/scripts/trading/scripts")
LOG_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/logs")
ARCHIVE_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/news/combined")
VENV_PY = os.path.join(os.path.dirname(TRADING_SCRIPTS), ".venv/bin/python3")
SUB_TIMEOUT = 240  # 秒/个

os.makedirs(ARCHIVE_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "daily-1450-combined.log")
LOCK_PATH = os.path.join(LOG_DIR, "daily-1450-combined.lock")

# ── 子脚本定义：name, argv, cwd ──
SECTIONS = [
    {
        "title": "【S10 信号】",
        "cmd": [VENV_PY, os.path.join(TRADING_SCRIPTS, "s10_live_signal.py")],
        "cwd": TRADING_SCRIPTS,
    },
    {
        "title": "【大盘/板块复盘】",
        "cmd": [VENV_PY, os.path.join(TRADING_SCRIPTS, "daily_board_review_v6.py")],
        "cwd": TRADING_SCRIPTS,
    },
    {
        "title": "【板块资金流（截至HH:MM）】",
        "cmd": [
            VENV_PY,
            os.path.join(TRADING_SCRIPTS, "ths/ths_hy_moneyflow.py"),
            "--print-report",
        ],
        "cwd": TRADING_SCRIPTS,
    },
]

SEP = "━" * 30


def log(msg: str) -> None:
    """只写文件日志，不污染 stdout（stdout = cron 投递内容）。"""
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")


def clean_output(name: str, raw: str) -> str:
    """清理子脚本输出的机器/进度噪声行，保留报告主体。

    注意：保留空行（压缩连续空行→1个）——markdown 表格必须以空行终止，
    否则飞书会把表格后的文本续接成表格行。
    """
    lines = []
    prev_blank = False
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            if not prev_blank:
                lines.append("")
            prev_blank = True
            continue
        prev_blank = False
        # 装饰分隔线（====）
        if set(s) == {"="}:
            continue
        # 机器JSON / 存档提示
        if s.startswith("DATA:"):
            continue
        if s.startswith("✅ 已存档") or s.startswith("已保存:"):
            continue
        # 全市场扫描：过滤进度行（[HH:MM:SS] 时间戳 / 加载计数 / 候选计数）
        if "全市场动量扫描" in name:
            if re.match(r"^\[\d{2}:\d{2}:\d{2}\]", s):
                continue
            if s.startswith(("加载 ", "候选", "达标", "最新交易日")):
                continue
        lines.append(line.rstrip())
    return "\n".join(lines)


def _split_cells(line: str) -> list[str]:
    """智能切分空格对齐行 → 单元格列表。

    规则：
    - 用 2+ 连续空格分大块（对齐表格的列边界）
    - 每个大块内部再按单空格拆（对齐表格单元格内用单空格，
      如 '代码 名称'、'50 传媒/游戏'、'1 512980 传媒ETF广发'）
    - 大块数 <2 → 普通文本行，原样返回
    注意：ETF/股票名称本身不含空格，单空格拆分不会误伤名称。
    """
    parts = re.split(r"\s{2,}", line.strip())
    cells = [p.strip() for p in parts if p.strip()]
    if len(cells) < 2:
        return [line.strip()]  # 不是对齐表格 → 单 cell，保持原样
    final = []
    for c in cells:
        sub = [p.strip() for p in c.split(" ") if p.strip()]
        final.extend(sub)
    return final


def _cells_to_md_table(cells: list[str], max_col: int = 30) -> str:
    """单元格列表 → markdown 表格行，长单元格截断。"""
    truncated = [c if len(c) <= max_col else c[:max_col - 1] + "…" for c in cells]
    return "| " + " | ".join(truncated) + " |"


def format_feishu_body(name: str, body: str) -> str:
    """把子脚本输出转成飞书友好的紧凑 markdown：
    - 空格对齐的列 → markdown 表格（飞书按等宽渲染更整齐）
    - 纯文本/列表行原样保留
    - 长单元格截断（备注列 >30 字符截到 29+…）
    """
    out: list[str] = []
    md_lines: list[tuple[str, int]] = []  # (原行, 列数) 攒表格块
    in_md_table = False  # 上一输出行是否属于 markdown 表格（防飞书续接）

    def flush_table():
        nonlocal md_lines
        if not md_lines:
            return
        cols = max(n for _, n in md_lines)
        # 表头：用第一条对齐行的列名（若含常见表头词）否则空占位
        first_cells = _split_cells(md_lines[0][0])
        if any(k in " ".join(first_cells) for k in ("斜率", "代码", "名称", "板块", "现价", "量比", "强度", "涨幅")):
            header_cells = first_cells
            data_lines = md_lines[1:]
        else:
            header_cells = [f"列{i+1}" for i in range(cols)]
            data_lines = md_lines
        while len(header_cells) < cols:
            header_cells.append("")
        out.append("| " + " | ".join(header_cells[:cols]) + " |")
        out.append("|" + "|".join(["---"] * cols) + "|")
        for raw, n in data_lines:
            cells = _split_cells(raw)
            while len(cells) < cols:
                cells.append("")
            out.append(_cells_to_md_table(cells[:cols]))
        md_lines = []
        # 表格结束必须补空行：飞书会把表格后的文本续接成表格行（2026-08-31 坑3实例）
        if out and out[-1] != "":
            out.append("")
    for line in body.splitlines():
        s = line.strip()
        if not s:
            flush_table()
            # 保留空行：markdown 表格必须以空行终止，否则飞书续接成表格行
            if out and out[-1] != "":
                out.append("")
            continue
        # 表格头样式（┌ ── 之类装饰）跳过
        if set(s) <= {"─", "┌", "┐", "└", "┘", "│", "├", "┤", "┬", "┴", "┼", "-", "=", " ", "─"}:
            continue
        cells = _split_cells(s)
        # 判定为"对齐表格行"：≥2 列 且 非标题/列表/单行文本
        is_md_row = len(cells) >= 2 and not s.startswith(("🏆", "🔥", "📊", "💰", "📈", "📉", "📰", "💼", "⏰", "📌", "🔄", "✅", "⚠️", "📋", "──", "建议", "动量逻辑", "扫描范围", "候选", "达标", "*", "-", "|", "现价", "开盘", "止损", "净值", "每日复盘"))
        if is_md_row:
            flush_table()
            md_lines.append((s, len(cells)))
        elif s.startswith("|"):
            # 已是 markdown 表格/分隔行 → 原样放行；仅表格首行前补空行（连续行不拆散）
            flush_table()
            if not in_md_table and out and out[-1] != "":
                out.append("")
            out.append(line.rstrip())
            in_md_table = True
        else:
            flush_table()
            # 表格结束后接普通文本行 → 必须补空行，否则飞书把文本续接进表格
            if in_md_table and out and out[-1] != "":
                out.append("")
            in_md_table = False
            out.append(line.rstrip())
    flush_table()
    return "\n".join(out)


def extract_block(body: str, marker_prefix: str) -> tuple[str, str]:
    """抽取以 marker_prefix 开头的段落，返回 (段落, 去除段落后的正文)。"""
    lines = body.splitlines()
    start = next(
        (index for index, line in enumerate(lines)
         if line.strip().startswith(marker_prefix)),
        None,
    )
    if start is None:
        return "", body

    end = next(
        (index for index in range(start + 1, len(lines)) if not lines[index].strip()),
        len(lines),
    )
    block = "\n".join(lines[start:end]).strip()
    remaining = "\n".join(lines[:start] + lines[end:]).strip()
    return block, remaining


def run_section(section: dict) -> tuple[str, str]:
    """运行一个子脚本，返回 (标题, 输出文本)。任何异常都不外抛。"""
    title = section["title"]
    try:
        proc = subprocess.run(
            section["cmd"],
            cwd=section["cwd"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SUB_TIMEOUT,
        )
        if "板块资金流" in title:
            title = title.replace("HH:MM", datetime.now().strftime("%H:%M"))
        out = proc.stdout or ""
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            err_tail = "\n".join(err[-5:]) if err else "无 stderr"
            log(f"{title} exit={proc.returncode} stderr_tail={err_tail}")
            body = f"⚠️ 本区生成失败: exit={proc.returncode}\n{err_tail}"
            return title, body
        body = clean_output(title, out)
        body = format_feishu_body(title, body)
        if not body:
            body = "⚠️ 本区输出为空"
        return title, body
    except subprocess.TimeoutExpired:
        log(f"{title} 超时（>{SUB_TIMEOUT}s）")
        return title, f"⚠️ 本区生成失败: 运行超时（>{SUB_TIMEOUT}s）"
    except Exception as e:
        log(f"{title} 异常: {e}")
        return title, f"⚠️ 本区生成失败: {e}"


def main(today: Optional[str] = None) -> int:
    today = today or datetime.now().strftime("%Y-%m-%d")
    header = f"📊 收盘信号 {today} 14:50 合并版"

    log(f"===== {header} 开始 =====")
    parts = [header, ""]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(SECTIONS)) as ex:
        results = list(ex.map(run_section, SECTIONS))  # 保持 SECTIONS 顺序

    holdings_block = ""
    processed_results = []
    for title, body in results:
        if "大盘/板块复盘" in title:
            _, body = extract_block(body, "🏆 S10动量排名:")
            holdings_block, body = extract_block(body, "💼 持仓")
        processed_results.append((title, body))

    for title, body in processed_results:
        if title == "【S10 信号】" and holdings_block:
            body = f"{body}\n\n{holdings_block}"
        parts.append(SEP)
        parts.append(title)
        parts.append(SEP)
        parts.append(body)
        parts.append("")
    report = "\n".join(parts)

    # 归档
    archive_path = os.path.join(ARCHIVE_DIR, f"{today}.md")
    with open(archive_path, "w", encoding="utf-8") as f:
        # 与 stdout print(report) 字节一致（含尾随换行），保证归档==投递内容
        f.write(report + "\n")
    log(f"已归档: {archive_path}")

    # stdout = 投递内容（只有报告，无日志）
    print(report)
    return 0


if __name__ == "__main__":
    # cron 环境常无 LANG/UTF-8，stdout 可能是 ASCII，print 中文会崩；强制 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass
    try:
        lock_fd = open(LOCK_PATH, "w")
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("检测到另一个实例正在运行，跳过本次")
        sys.exit(0)
    try:
        sys.exit(main())
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()
