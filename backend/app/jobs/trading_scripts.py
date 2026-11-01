"""WorkBuddy automation 搬迁 — 交易采集/信号脚本族 scheduler 注册。

原调度: WorkBuddy 定时任务(本机 mac, 经 automation 触发 ~/projects/trading/scripts)
现调度: TSP scheduler 直接跑仓内副本 <repo>/scripts/trading (2026-10-19 由 NAS 外挂目录并入)
时点表(与原 automation 一致):
  08:25 briefing_materials (并调 news_collect_seg)
  08:30 news_analysis_input (素材, LLM 分析仍由 AI 层接)
  09:13 collect_nav_morning (ETF 净值 → S10 溢价卡数据源)
  09:33 opening_call_report (竞价报告)
  11:30 midday_scan (午间扫描)
  14:00 news_collect_seg
  14:50 daily_1450_combined (收盘信号合并版)
  15:35 akshare_collect (情绪/龙虎榜 → LGDB)
  18:10 collect_margin (两融)
  18:50 data_collection_report (数据采集日报, 2026-10-20 由 Hermes 迁入)
  18:40 news_analysis_input
  19:00 daily_board_review (板块+交易合并复盘)
  22:06 akshare_collect (晚盘补采)
  22:20 collect_remote_aux (大盘/概念/指数)
  22:21 news_collect_seg
  22:24 import_news_to_ext (seg JSON → ext 表 news_feed; 2026-11-01 补注册)
  22:30 build_news_count (新闻热度聚合 → news_count 扩展表)
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import datetime

logger = logging.getLogger(__name__)

# 脚本族已并入 TSP 仓库 (2026-10-19): 代码/T 数据统一走 <repo>/scripts/trading,
# 不再依赖仓外的 /vol1/1000/appdata/trading。TRADING_BASE 可被环境变量覆盖 (本地调试用)。
def _default_base() -> str:
    here = os.path.dirname(os.path.abspath(__file__))          # .../backend/app/jobs
    repo = os.path.dirname(os.path.dirname(os.path.dirname(here)))  # .../<repo>
    return os.path.join(repo, "scripts", "trading")


BASE = os.environ.get("TRADING_BASE") or _default_base()
VENV = BASE + "/.venv/bin/python"
LOGS = BASE + "/logs"


def _run(cmd: list, cwd: str = BASE) -> None:
    """统一执行器: 日志到 logs/, 失败 WARNING 不外抛。

    tsp.service 以 root 跑、环境里没有 HOME, 而被搬迁的 shell 脚本普遍用 `set -u`
    且引用 $HOME 拼路径 → 缺 HOME 会直接 unbound variable 退出 (2026-10-19 早报
    briefing_materials.sh 即因此 rc=1)。这里显式把 HOME/TRADING_BASE 注入子进程。
    """
    os.makedirs(LOGS, exist_ok=True)
    name = cmd[-1].split("/")[-1].replace(".py", "").replace(".sh", "")
    log_file = LOGS + "/" + name + "_" + datetime.now().strftime("%Y-%m-%d") + ".log"
    env = dict(os.environ)
    env.setdefault("HOME", BASE)
    env["TRADING_BASE"] = BASE
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=900, env=env)
        with open(log_file, "a", encoding="utf-8") as f:
            f.write("\n[" + datetime.now().strftime("%F %T") + "] rc=" + str(proc.returncode) + "\n")
            if proc.returncode != 0:
                f.write((proc.stderr or "")[-2000:])
                logger.warning("%s exit=%d", name, proc.returncode)
            else:
                logger.info("%s ok", name)
    except Exception as e:  # noqa: BLE001
        logger.warning("%s failed: %s", name, e)


def _venv_py(script: str):
    def _fn():
        _run([VENV, BASE + "/scripts/" + script])
    return _fn


def _bash(script: str):
    def _fn():
        _run(["bash", BASE + "/" + script])
    return _fn


def _news_briefing():
    from app.services.news_analysis import run_news_briefing
    run_news_briefing()


def _news_analyze(slot: str):
    def _fn():
        from app.services.news_analysis import run_news_midday, run_news_evening
        (run_news_midday if slot == "midday" else run_news_evening)()
    return _fn


def _week_review():
    """周末交易复盘 (原 WorkBuddy 自动化, 周六 10:00)。"""
    from app.services.week_review import run_week_review
    run_week_review()


def _memory_audit():
    """Agent 记忆/技能体检 (每周一 07:30)。

    只读检查：事实注册表探活、各 agent 记忆的陈旧引用、技能失效路径、跨 agent 一致性。
    规则源 docs/agent-facts.yaml，报告落 scripts/trading/logs/memory_audit_<date>.log，
    有 FAIL 时推 wb_tasks 看板。
    """
    repo = os.path.dirname(os.path.dirname(BASE))
    script = os.path.join(repo, "scripts", "ops", "memory_audit.py")
    py = os.path.join(repo, "backend", ".venv", "bin", "python")
    if not (os.path.isfile(script) and os.path.isfile(py)):
        logger.warning("memory_audit 跳过: 脚本或解释器不存在 (%s)", script)
        return
    os.makedirs(LOGS, exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    log_file = os.path.join(LOGS, "memory_audit_" + day + ".log")
    env = dict(os.environ)
    # launchd 托管的进程 HOME/PATH 不完整，expanduser 与 sqlite3 都会失效
    env.setdefault("HOME", os.path.dirname(os.path.dirname(repo)))
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:" + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [py, script], cwd=repo, capture_output=True, text=True, timeout=900, env=env
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(out)
        if proc.returncode == 0:
            logger.info("memory_audit ok")
            return
        tail = "\n".join(out.strip().splitlines()[-30:])
        logger.warning("memory_audit FAIL:\n%s", tail)
        try:
            from app.services.news_analysis import _push_wb

            _push_wb(
                "Agent 记忆/技能体检 " + day,
                "体检发现问题，详见 scripts/trading/logs/memory_audit_%s.log\n\n```\n%s\n```" % (day, tail),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("memory_audit 推送失败: %s", e)
    except Exception as e:  # noqa: BLE001
        logger.warning("memory_audit failed: %s", e)


def _memory_sync():
    """用户级记忆跨端体检 (每天 07:30)。

    背景：用户级长期记忆存在两份且互不共享 ——
      ~/.deepseek-harness/MEMORY.md（dsh-memory-palace 注入给 agent）
      ~/.workbuddy/MEMORY.md（WorkBuddy 桌面版读取）
    写在 A 里的偏好 B 侧 agent 看不到（2026-10-23 实测：两份零重复、完全互补，
    「少用图表/语气正式/小鹤双拼」只在 WB 侧，导致 agent 输出形式长期靠猜）。

    本任务只读：扫两份文件，报缺失主题/矛盾/陈旧/体积。**绝不修改任何文件** ——
    与 memory_audit.py 同一红线，合并动作留给人或上层 agent。
    报告落 scripts/trading/logs/memory_sync_<date>.log，有 FAIL 时推 wb_tasks 看板。
    """
    repo = os.path.dirname(os.path.dirname(BASE))
    script = os.path.join(repo, "scripts", "ops", "memory_sync.py")
    py = os.path.join(repo, "backend", ".venv", "bin", "python")
    if not (os.path.isfile(script) and os.path.isfile(py)):
        logger.warning("memory_sync 跳过: 脚本或解释器不存在 (%s)", script)
        return
    os.makedirs(LOGS, exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    log_file = os.path.join(LOGS, "memory_sync_" + day + ".log")
    env = dict(os.environ)
    # launchd 托管的进程 HOME/PATH 不完整，expanduser 会展开到错误位置
    env.setdefault("HOME", os.path.dirname(os.path.dirname(repo)))
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:" + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [py, script], cwd=repo, capture_output=True, text=True, timeout=300, env=env
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(out)
        if proc.returncode == 0:
            logger.info("memory_sync ok -> %s", log_file)
            return
        tail = "\n".join(out.strip().splitlines()[-30:])
        logger.warning("memory_sync FAIL:\n%s", tail)
        try:
            from app.services.news_analysis import _push_wb

            _push_wb(
                "用户级记忆跨端体检 " + day,
                "两份用户级记忆存在分歧/风险，详见 scripts/trading/logs/memory_sync_%s.log\n\n```\n%s\n```" % (day, tail),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("memory_sync 推送失败: %s", e)
    except Exception as e:  # noqa: BLE001
        logger.warning("memory_sync failed: %s", e)


def _memory_review():
    """记忆语义复核 L2 (每周一 08:00，接 L1 07:30 的报告)。

    照 Hermes 的 L1(机械) + L2(智能) 双层：L1 脚本只能查「结构性」问题
    （体积/失效路径/自称废弃），查不出「已过期但没自认废」的语义过时 ——
    那需要读上下文判断，只能交给 LLM。

    **节流（用户对 token 极敏感）**：
      1. 只在 L1 有 P1/P2 或 WARN 时才调 LLM，全绿直接跳过；
      2. 单次上限 max_tokens=1500，报告截断喂入；
      3. 每周一次，不随会话触发。
    **只出清单不改文件** —— 与 L1/L2 共同红线，落笔需人工确认。
    """
    repo = os.path.dirname(os.path.dirname(BASE))
    log_dir = LOGS
    today = datetime.now().strftime("%Y-%m-%d")
    os.makedirs(log_dir, exist_ok=True)

    # 1) 先跑 L1 拿机器可读结果
    script = os.path.join(repo, "scripts", "ops", "memory_sync.py")
    py = os.path.join(repo, "backend", ".venv", "bin", "python")
    if not (os.path.isfile(script) and os.path.isfile(py)):
        logger.warning("memory_review 跳过: L1 脚本或解释器不存在")
        return
    env = dict(os.environ)
    env.setdefault("HOME", os.path.dirname(os.path.dirname(repo)))
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:" + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [py, script, "--json"], cwd=repo, capture_output=True, text=True, timeout=300, env=env
        )
        l1 = json.loads(proc.stdout or "{}")
    except Exception as e:  # noqa: BLE001
        logger.warning("memory_review: L1 执行/解析失败，跳过 LLM: %s", e)
        return

    # 2) 节流闸门：全绿不调 LLM
    l1_items = l1.get("l1") or []
    p12 = [x for x in l1_items if x.get("level") in ("P1", "P2")]
    warns = [x for x in l1.get("issues", []) if x.get("level") == "WARN"]
    if not p12 and not warns:
        logger.info("memory_review: L1 全绿 (P3=%d)，不调 LLM", len(l1_items))
        return

    # 3) 组 prompt（只喂摘要，不喂全文，控 token）
    summary = {
        "L1_P1P2": p12[:10],
        "WARN": [w.get("detail") for w in warns][:10],
        "主题缺口": {k: v for k, v in (l1.get("topics") or {}).items() if len(v) == 1},
    }
    prompt = (
        "你是 TSP 项目的记忆治理员。下面是机械层(L1)扫出的问题清单，请做它做不了的"
        "**语义判定**，输出 Markdown 待办清单：\n"
        "1. 只挑「确实过期/会误导未来 agent」的条目，最多 5 条；\n"
        "2. 每条格式：`文件:行号 → 问题 → 建议改法`；\n"
        "3. 讲历史坑（含「曾/历史/已作废」等词）的条目**不要报**，它们在正确表达过去；\n"
        "4. 没有真问题时直接输出 `无实质问题`，不要凑数。\n\n"
        f"记忆文件位置：{repo}/AGENTS.md、{repo}/.workbuddy/memory/MEMORY.md\n\n"
        f"L1 清单：\n```json\n{json.dumps(summary, ensure_ascii=False)[:4000]}\n```"
    )

    # 4) 调 LLM（复用面板「AI 设置」的 provider；未配置或失败则只落 L1）
    #
    # ⚠️ 必须用 stream_ai_text，不要用 generate_ai_text（2026-10-23 实测）。
    # 当前 AI 网关 http://10.10.10.12:8326/v1 对**非流式**请求也强制返回
    # content-type: text/event-stream（即使不传 stream 参数），OpenAI SDK 因此拿到
    # 原始字符串而非 response 对象 → generate_ai_text 内部 `if not resp.choices`
    # 抛 AttributeError: 'str' object has no attribute 'choices'。
    # 这是网关与 SDK 的兼容差异，不是配置错误（ai_base_url / ai_api_key 均已正确）。
    # 流式路径正常：实测 3.7s / 85 字，内容正确。
    out_text = ""
    try:
        import asyncio

        from app.services.ai_provider import ai_configured, stream_ai_text

        if not ai_configured():
            logger.info("memory_review: AI 未配置，跳过 L2（只落 L1 结果）")
        else:
            async def _collect() -> str:
                parts: list[str] = []
                async for piece in stream_ai_text(
                    [{"role": "user", "content": prompt}],
                    temperature=0.2,
                    max_tokens=1500,
                    timeout=180.0,
                ):
                    parts.append(piece)
                return "".join(parts)

            out_text = (asyncio.run(_collect()) or "").strip()
    except Exception as e:  # noqa: BLE001
        logger.info("memory_review: LLM 调用失败 (%s)，仅落 L1 结果", type(e).__name__)

    log_file = os.path.join(log_dir, f"memory_review_{today}.log")
    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"# L2 语义复核 {today}\n\n## L1 摘要\n")
        f.write(f"P1/P2 {len(p12)} 条, WARN {len(warns)} 条\n\n## L2 判定\n")
        f.write(out_text or "(LLM 未启用或调用失败，仅 L1 结果)")
    logger.info("memory_review -> %s", log_file)

    if out_text and "无实质问题" not in out_text:
        try:
            from app.services.news_analysis import _push_wb

            _push_wb(f"记忆语义复核 {today}", out_text[:3000])
        except Exception as e:  # noqa: BLE001
            logger.warning("memory_review 推送失败: %s", e)


COLLECT_REPORT_PY = "/usr/bin/python3"


def _collect_report():
    """数据采集日报 (原 Hermes 工作日 18:50，2026-10-20 迁入)。

    核 9 张 LGDB 表当天是否到位（板块/概念/5分钟K/情绪/日K/两融/龙虎榜/净值/大盘），
    输出推 wb_tasks 看板，全文落 logs/collect_report_<date>.log。

    注意：不用 _venv_py —— scripts/trading/.venv 是 NAS 带过来的 Linux venv，
    macOS 上不可执行（见 COLLECT_REPORT_PY 注释）。
    """
    script = BASE + "/scripts/data_collection_report.py"
    if not os.path.isfile(script):
        logger.warning("collect_report 跳过: 脚本不存在 %s", script)
        return
    if not os.path.isfile(COLLECT_REPORT_PY):
        logger.warning("collect_report 跳过: 解释器不存在 %s", COLLECT_REPORT_PY)
        return
    os.makedirs(LOGS, exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    log_file = os.path.join(LOGS, "collect_report_" + day + ".log")
    env = dict(os.environ)
    env.setdefault("HOME", BASE)
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:" + env.get("PATH", "")
    try:
        proc = subprocess.run(
            [COLLECT_REPORT_PY, script], cwd=BASE,
            capture_output=True, text=True, timeout=600, env=env,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        with open(log_file, "w", encoding="utf-8") as f:
            f.write(out)
        if proc.returncode != 0:
            logger.warning("collect_report exit=%d:\n%s", proc.returncode,
                           "\n".join(out.strip().splitlines()[-15:]))
        else:
            logger.info("collect_report ok")
        try:
            from app.services.news_analysis import _push_wb
            _push_wb("数据采集日报 " + day, "```\n" + out.strip()[-3500:] + "\n```")
        except Exception as e:  # noqa: BLE001
            logger.warning("collect_report 推送失败: %s", e)
    except Exception as e:  # noqa: BLE001
        logger.warning("collect_report failed: %s", e)


def register_trading_jobs(scheduler) -> None:
    """注册全部交易脚本时点 job (工作日)。cron 触发对齐原 automation。"""
    from apscheduler.triggers.cron import CronTrigger

    jobs = [
        ("tb_briefing_materials", "mon-fri", 8, 25, _bash("hermes_scripts/briefing_materials.sh")),
        ("tb_news_input_0830", "mon-fri", 8, 30, _bash("hermes_scripts/news_analysis_input.sh")),
        # 早报 LLM (原 hermes「每日财经+机会分析」8:30)
        ("tb_news_briefing", "mon-fri", 8, 35, _news_briefing),
        ("tb_nav_morning", "mon-fri", 9, 13, _venv_py("collect_nav_morning.py")),
        ("tb_opening_call", "mon-fri", 9, 30, _venv_py("opening_call_report.py")),
        ("tb_midday_scan", "mon-fri", 11, 30, _venv_py("midday_scan.py")),
        ("tb_news_seg_1400", "mon-fri", 14, 0, _bash("hermes_scripts/news_collect_seg.sh")),
        ("tb_news_seg_1830", "mon-fri", 18, 30, _bash("hermes_scripts/news_collect_seg.sh")),
        ("tb_news_input_1410", "mon-fri", 14, 10, _bash("hermes_scripts/news_analysis_input.sh")),
        # 盘中 LLM 新闻分析 (原 hermes np-midday-1415)
        ("tb_news_midday", "mon-fri", 14, 15, _news_analyze("midday")),
        ("tb_precollect_1445", "mon-fri", 14, 45, _venv_py("collect_remote_aux.py")),
        ("tb_daily_1450", "mon-fri", 14, 50, _venv_py("daily_1450_combined.py")),
        ("tb_akshare_1535", "mon-fri", 15, 35, _venv_py("akshare_collect.py")),
        ("tb_remote_aux_1535", "mon-fri", 15, 35, _venv_py("collect_remote_aux.py")),
        ("tb_margin_1810", "mon-fri", 18, 10, _bash("scripts/collect_margin.sh")),
        ("tb_collect_report", "mon-fri", 18, 50, _collect_report),
        ("tb_news_input_1840", "mon-fri", 18, 40, _bash("hermes_scripts/news_analysis_input.sh")),
        # 晚间 LLM 新闻分析 (原 hermes np-evening-1845)
        ("tb_news_evening", "mon-fri", 18, 45, _news_analyze("evening")),
        ("tb_board_review", "mon-fri", 19, 0, _bash("hermes_scripts/daily_board_review.sh")),
        ("tb_akshare_2206", "mon-fri", 22, 6, _venv_py("akshare_collect.py")),
        ("tb_remote_aux_2220", "mon-fri", 22, 20, _venv_py("collect_remote_aux.py")),
        ("tb_news_seg_2221", "mon-fri", 22, 21, _bash("hermes_scripts/news_collect_seg.sh")),
        # 新闻落库: 把 22:21 那轮 seg JSON 导入 ext 表 news_feed。
        # 2026-11-01 补: 此前 import_news_to_ext.py **全仓无调用点、无调度注册** ——
        # 采集 (seg log rc=0) 与聚合 (build_news_count rc=0) 都正常, 断点恰在中间这步,
        # 导致 news_feed / news_count 两表同时停更 (实测停在 date=2026-10-27, 断 3 个
        # 交易日却无人发现)。必须排在 22:21 采集之后、22:30 聚合之前。
        ("tb_news_import_2224", "mon-fri", 22, 24, _venv_py("import_news_to_ext.py")),
        # 新闻热度聚合: 必须排在各次 news_collect_seg 之后 (08:25/14:00/18:30/22:21),
        # 且必须排在 import_news_to_ext (22:24) 之后 —— 它读的是 news_feed 表。
        # 22:30 取当日最后一轮 seg 已落盘的时刻, 把 news_feed 聚合成 news_count。
        ("tb_news_count", "mon-fri", 22, 30, _venv_py("build_news_count.py")),
        # 周末复盘 LLM (原 WorkBuddy「A股周末交易复盘」SAT 10:00)
        ("tb_week_review", "sat", 10, 0, _week_review),
        # Agent 记忆/技能体检 (每周一 07:30，只读)
        ("tb_memory_audit", "mon", 7, 30, _memory_audit),
        # 用户级记忆跨端体检 L1 (每天 07:30，只读；与 tb_memory_audit 不同日错开)
        ("tb_memory_sync", "*", 7, 30, _memory_sync),
        # 记忆语义复核 L2 (每周一 08:00，接 L1 报告；全绿不调 LLM 以省 token)
        ("tb_memory_review", "mon", 8, 0, _memory_review),
    ]
    for jid, day, h, m, fn in jobs:
        scheduler.add_job(
            fn,
            trigger=CronTrigger(day_of_week=day, hour=h, minute=m, timezone="Asia/Shanghai"),
            id=jid,
            misfire_grace_time=600,
            replace_existing=True,
        )
    logger.info("trading scripts jobs registered: %d", len(jobs))
