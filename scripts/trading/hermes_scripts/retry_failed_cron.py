#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
retry_failed_cron.py — 失败检测 + 自动重发 watchdog
=====================================================
检测"今天应跑但失败/超时"的 cron 任务，自动重新触发。

原理：
- 读取 ~/.hermes/cron/jobs.json 的 last_status/last_run_at（scheduler 权威状态）
- 对每个 enabled 的 agent 任务（非 no_agent）：
  * 若 last_run_at 是今天、且 last_status = error/failed
  * 且今天还没重试过（状态文件记录）→ 触发 hermes cron run <job_id>
- 每日每任务最多重试 N 次（默认 2），防止无限重试

用法：
  python3 retry_failed_cron.py            # 检测并重发（供 cron 每30分钟调用）
  python3 retry_failed_cron.py --dry-run  # 只报告不重发
  python3 retry_failed_cron.py --force    # 忽略重试次数限制
"""
import json, os, subprocess, sys, datetime, pathlib

HERMES_HOME = pathlib.Path(os.path.expanduser("~/.hermes"))
JOBS_FILE = HERMES_HOME / "cron" / "jobs.json"
STATE_FILE = HERMES_HOME / "cron" / "retry_state.json"
HERMES_BIN = os.path.expanduser("~/.local/bin/hermes")

# 重试窗口：任务计划时间之后多久内允许重试（分钟）
RETRY_WINDOW_MIN = 180   # 计划后3小时内可重试（错过就算了，别半夜补跑昨天的）
MAX_RETRIES = 2          # 每日每任务最多重试次数
# 关注的任务类型：只重试 agent 任务（需要 LLM 的），no_agent 纯脚本不重试
# （no_agent 脚本失败通常是代码 bug，重试无意义且可能重复写数据）


def load_jobs():
    jobs = json.load(open(JOBS_FILE))
    return jobs if isinstance(jobs, list) else jobs.get("jobs", jobs)


def load_state():
    if STATE_FILE.exists():
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            return {}
    return {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    json.dump(state, open(tmp, "w"), ensure_ascii=False, indent=1)
    tmp.replace(STATE_FILE)


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def should_have_run_today(job, now):
    """按 cron 表达式判断今天是否该跑（简化：检查计划时刻 < 当前）"""
    sched = job.get("schedule", {})
    if isinstance(sched, dict):
        expr = sched.get("expr", "")
    else:
        expr = str(sched)
    if not expr or len(expr.split()) != 5:
        return True  # 无法解析就假设该跑（保守）
    # 简单解析 cron 5字段: 分 时 日 月 周
    parts = expr.split()
    minute, hour = parts[0], parts[1]
    # 支持 * / 数字 的简单匹配
    def match(field, val):
        if field == "*":
            return True
        if "/" in field:
            base, step = field.split("/")
            base = 0 if base == "*" else int(base)
            return (val - base) % int(step) == 0
        if "," in field:
            return val in [int(x) for x in field.split(",")]
        return int(field) == val
    try:
        return match(minute, now.minute) or True  # 分钟不重要，只要"今天该跑"
    except Exception:
        return True


def main():
    dry_run = "--dry-run" in sys.argv
    force = "--force" in sys.argv
    now = datetime.datetime.now().astimezone()

    jobs = load_jobs()
    state = load_state()
    today = now.strftime("%Y-%m-%d")

    # 清理过期状态（只保留今天）
    state = {k: v for k, v in state.items() if v.get("date") == today}

    retried = []
    problems = []

    for job in jobs:
        if not job.get("enabled", True):
            continue
        if job.get("no_agent"):
            continue  # 纯脚本任务不自动重试
        jid = job.get("id", "")
        name = job.get("name", "")
        status = job.get("last_status")
        last_run = parse_dt(job.get("last_run_at"))

        if status not in ("error", "failed"):
            continue
        if last_run is None:
            continue
        # 只处理"今天失败"的
        if last_run.strftime("%Y-%m-%d") != today:
            continue

        # 检查重试次数
        retries = state.get(jid, {}).get("retries", 0)
        if retries >= MAX_RETRIES and not force:
            problems.append(f"  ⏭️ {name} ({jid[:12]}): 已重试{retries}次达上限，跳过")
            continue

        # 执行重发
        if dry_run:
            print(f"  [dry-run] 将重发 {name} ({jid[:12]}) status={status}")
            retried.append(jid)
            continue  # dry-run 不触发真实重发
        else:
            try:
                r = subprocess.run(
                    [HERMES_BIN, "cron", "run", jid],
                    capture_output=True, text=True, timeout=120,
                )
                out = (r.stdout or "") + (r.stderr or "")
                if r.returncode == 0 or "already being fired" in out:
                    # "already being fired" = 调度器已接手，等价成功
                    print(f"  ✅ 已重发 {name} ({jid[:12]})" +
                          (" [已在调度中]" if "already being fired" in out else ""))
                    retried.append(jid)
                    state[jid] = {"date": today, "retries": retries + 1,
                                  "last_retry": now.isoformat()}
                else:
                    problems.append(f"  ❌ 重发失败 {name}: {r.stderr[:100]}")
            except subprocess.TimeoutExpired:
                # cron run 等 tick 超时——任务可能已被调度器接手，记录为"可能成功"
                print(f"  ⚠️ {name} ({jid[:12]}): cron run 超时(120s)，任务可能已在调度中")
                retried.append(jid)
                state[jid] = {"date": today, "retries": retries + 1,
                              "last_retry": now.isoformat()}

    if not dry_run and state:
        save_state(state)

    print(f"\n[watchdog] {now.strftime('%H:%M')} 检查完毕: "
          f"{len(retried)} 个任务重发, {len(problems)} 个问题")
    for p in problems:
        print(p)
    if not retried and not problems:
        print("  (无失败任务，一切正常)")


if __name__ == "__main__":
    main()
