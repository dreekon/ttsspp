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
"""
from __future__ import annotations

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
        # 周末复盘 LLM (原 WorkBuddy「A股周末交易复盘」SAT 10:00)
        ("tb_week_review", "sat", 10, 0, _week_review),
        # Agent 记忆/技能体检 (每周一 07:30，只读)
        ("tb_memory_audit", "mon", 7, 30, _memory_audit),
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
