#!/usr/bin/env python3
"""Migrate eight Hermes cron jobs onto DSH native schedule tasks.

The Hermes side (``~/.hermes/cron/jobs.json``) owns the eight daily/periodic
operations of the TSP stack. DSH owns a host-persistent reminder store
(``@deepseek-ai/dsh-schedule``) that wakes a Session and delivers the prompt
as a follow-up message. This script bridges the two:

* every schedule row is bound to one DSH Session whose ``cwd`` is
  ``/Users/admin`` so the sandbox may execute ``~/.hermes/scripts/*.sh``;
* script-shaped jobs become an agent instruction that runs the script and
  only pushes to the WeCom group when the script produced real output;
* agent-shaped jobs keep their original prompt and gain a WeCom push footer.

DSH exposes no Remote RPC for task creation: ``schedule_create`` is an agent
tool, and it always binds the new row to the calling Session. Creation is
therefore driven through the agent itself, one prompt per task. The script is
idempotent: existing rows are matched by title and never duplicated.

Usage::

    python3 scripts/ops/dsh_schedule_migrate.py backup
    python3 scripts/ops/dsh_schedule_migrate.py session
    python3 scripts/ops/dsh_schedule_migrate.py migrate
    python3 scripts/ops/dsh_schedule_migrate.py catalog
    python3 scripts/ops/dsh_schedule_migrate.py pause-hermes
    python3 scripts/ops/dsh_schedule_migrate.py status
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dsh_rpc import DshClient, DshError  # noqa: E402  (path bootstrap above)

# -- constants ---------------------------------------------------------------

HERMES_HOME = os.environ.get("HERMES_HOME", "/Users/admin/.hermes")
HERMES_JOBS = os.path.join(HERMES_HOME, "cron", "jobs.json")
HERMES_SCRIPT_DIR = os.path.join(HERMES_HOME, "scripts")
HERMES_BIN = os.environ.get("HERMES_BIN", "/Users/admin/.local/bin/hermes")
DSH_SCHEDULE_JSON = os.path.join(os.environ.get("DSH_HOME", "/Users/admin/.dsh"),
                                 "storages", "schedule.json")

SESSION_ID = "tsp-ops-session-a"
SESSION_TITLE = "TSP 运维定时任务-A"
SESSION_CWD = "/Users/admin"
# Unattended delivery must not stop on a human approval prompt.
PERMISSION_PRESET = "danger-full-access"

WECOM_TARGET = "wecom:woJjdZUAAANWp5DaiX0wagxHoPPngQGA"
HERMES_SEND = "/Users/admin/.local/bin/hermes send"
TIME_ZONE = "Asia/Shanghai"

# The eight migrated tasks. ``cron`` is copied verbatim from the Hermes job;
# DSH canonicalises the expression on storage, and the Hermes and DSH
# dialects agree field by field (five-field Vixie).
TASK_SPECS: List[Dict[str, Any]] = [
    {"n": 1, "hermes_id": "7c8efa44a453", "title": "TSP-系统健康检查",
     "cron": "30 16 * * 1-5", "kind": "script"},
    {"n": 2, "hermes_id": "dc55e3cefda3", "title": "TSP-SKILL机械检测",
     "cron": "0 3 */3 * *", "kind": "script"},
    {"n": 3, "hermes_id": "9010bca25379", "title": "TSP-周日雷达周报",
     "cron": "0 21 * * 0", "kind": "agent"},
    {"n": 4, "hermes_id": "d821e0832ae1", "title": "TSP-Skill深度分析",
     "cron": "30 3 */3 * *", "kind": "agent"},
    {"n": 5, "hermes_id": "6b2b23bccf68", "title": "TSP-长任务进度看护",
     "cron": "*/5 8-23 * * *", "kind": "script"},
    {"n": 6, "hermes_id": "6c18e9c72d47", "title": "TSP-记忆Skill过期审计",
     "cron": "20 4 */3 * *", "kind": "script"},
    {"n": 7, "hermes_id": "a7f60a3b2551", "title": "TSP-记忆Skill语义复核",
     "cron": "10 7 */3 * *", "kind": "agent"},
    {"n": 8, "hermes_id": "e3a5353b069b", "title": "TSP-日志轮转",
     "cron": "10 6 * * *", "kind": "script"},
]

# Footnote appended to every agent-shaped job. The WeCom push is done by the
# agent through the Hermes CLI because DSH itself has no WeCom transport.
#
# The message body is a POSITIONAL argument of ``hermes send``; the CLI has no
# ``--text`` flag (passing one aborts with "unrecognized arguments: --text").
AGENT_PUSH_FOOTER = (
    "\n\n执行完成后，把结果摘要（800 字以内）推送到企业微信群：\n"
    f"{HERMES_SEND} --to {WECOM_TARGET} \"<结果摘要>\"\n"
    "（注意：消息正文是位置参数，hermes send 没有 --text 选项）\n"
    "若执行失败，同样推送失败原因，不要静默。"
)

SCRIPT_PROMPT_TEMPLATE = """执行运维脚本 {script_path}。
要求：
1. 用 bash 工具运行该脚本，命令形如：bash {script_path}
2. 脚本可能耗时较长：若 60 秒未返回，改用 run_in_background 拿到 job id，再用 job_output 轮询直到结束（不要反复重启脚本）
3. 收集 stdout 与 stderr
4. 只有在脚本**有实质产出**（非空输出、或输出中出现成功/失败结论）时，才推送：
   {hermes_send} --to {wecom_target} "<整理后的结果摘要，控制在 800 字以内>"
   （注意：消息正文是位置参数，hermes send 没有 --text 选项）
5. 若脚本无任何输出，视为「本次无需通知」，**不要推送任何消息**，只在本 Session 里记录一行结论
6. 若脚本报错，把错误摘要按上面同一条命令推送到 wecom，并说明失败原因"""


# -- helpers -----------------------------------------------------------------

def log(message: str) -> None:
    """Print one progress line to stdout."""
    print(message, flush=True)


def load_hermes_jobs() -> Dict[str, Dict[str, Any]]:
    """Return the Hermes cron jobs keyed by job id.

    Returns:
        Mapping of job id to the raw job object.

    Raises:
        RuntimeError: If ``jobs.json`` is missing or unparsable.
    """
    try:
        with open(HERMES_JOBS, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"cannot read {HERMES_JOBS}: {error}") from error
    jobs = data if isinstance(data, list) else data.get("jobs", data)
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return {str(job.get("id")): job for job in jobs if isinstance(job, dict)}


def script_path_for(job: Dict[str, Any]) -> str:
    """Return the absolute path of a script-shaped job's script.

    The file name is taken verbatim from the Hermes job's ``script`` field;
    only the directory prefix is added.

    Args:
        job: Raw Hermes job object.

    Returns:
        Absolute path of the script inside the Hermes scripts directory.

    Raises:
        RuntimeError: If the job carries no script name.
    """
    name = job.get("script")
    if not name:
        raise RuntimeError(f"Hermes job {job.get('id')} carries no script")
    return os.path.join(HERMES_SCRIPT_DIR, str(name))


def build_prompt(spec: Dict[str, Any], job: Dict[str, Any]) -> str:
    """Build the DSH reminder prompt for one task.

    Script-shaped jobs get the execution template with the verbatim script
    path; agent-shaped jobs keep their original Hermes prompt and gain the
    WeCom push footer.

    Args:
        spec: Entry of :data:`TASK_SPECS`.
        job: Raw Hermes job object for the same task.

    Returns:
        The reminder prompt to store on the DSH schedule row.
    """
    if spec["kind"] == "script":
        return SCRIPT_PROMPT_TEMPLATE.format(
            script_path=script_path_for(job),
            hermes_send=HERMES_SEND,
            wecom_target=WECOM_TARGET,
        )
    prompt = str(job.get("prompt") or "")
    return prompt + AGENT_PUSH_FOOTER


def find_session(client: DshClient, session_id: str) -> Optional[Dict[str, Any]]:
    """Return the Session summary for ``session_id`` when it exists."""
    for item in client.session_list():
        if item.get("sessionId") == session_id:
            return item
    return None


def wait_for_turn_idle(client: DshClient, session_id: str, timeout: float = 900.0) -> None:
    """Block until the Session reports no running turn.

    Args:
        client: Connected DSH client.
        session_id: Session to watch.
        timeout: Maximum seconds to wait.

    Raises:
        TimeoutError: If the Session is still running after ``timeout``.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        summary = find_session(client, session_id)
        if summary is None:
            return
        if not summary.get("running", False):
            return
        time.sleep(3)
    raise TimeoutError(f"session {session_id} still running after {timeout:.0f}s")


def catalog_by_title(client: DshClient) -> Dict[str, Dict[str, Any]]:
    """Return the schedule catalog keyed by task title."""
    return {str(row.get("title")): row for row in client.catalog()}


def catalog_by_folded_title(client: DshClient) -> Dict[str, Dict[str, Any]]:
    """Return the schedule catalog keyed by case-folded task title.

    The agent that creates a row may normalise the capitalisation of the
    requested title, so matching has to ignore case.
    """
    return {str(row.get("title")).casefold(): row for row in client.catalog()}


def retitle_row(client: DshClient, row: Dict[str, Any], title: str) -> bool:
    """Correct the stored title of one row.

    The update is a compare-and-set against the complete observed record, so
    the captured fields must match what the store currently holds.

    Args:
        client: Connected DSH client.
        row: Catalog row as observed.
        title: Title the row must carry.

    Returns:
        ``True`` when the title now matches.
    """
    if row.get("title") == title:
        return True
    expected = {
        key: row[key]
        for key in ("id", "kind", "title", "prompt", "expression", "timeZone", "scheduledAt")
        if key in row
    }
    result = client.schedule_update(
        {"id": row["id"], "sessionId": SESSION_ID, "expected": expected, "title": title}
    )
    updated = bool(result.get("updated")) if isinstance(result, dict) else False
    log(f"[migrate] title corrected {row.get('title')!r} -> {title!r} "
        f"(updated={updated})")
    return updated


def backup_schedule_store(stamp: str) -> Optional[str]:
    """Copy the DSH schedule store aside before any mutation.

    Args:
        stamp: Timestamp suffix used in the backup file name.

    Returns:
        The backup path, or ``None`` when the store file does not exist.
    """
    if not os.path.exists(DSH_SCHEDULE_JSON):
        log(f"[backup] {DSH_SCHEDULE_JSON} does not exist, nothing to copy")
        return None
    target = f"{DSH_SCHEDULE_JSON}.bak-{stamp}"
    shutil.copy2(DSH_SCHEDULE_JSON, target)
    log(f"[backup] {DSH_SCHEDULE_JSON} -> {target}")
    return target


def hermes_cron(*args: str) -> Tuple[int, str, str]:
    """Run the Hermes CLI and capture its output.

    Args:
        *args: Arguments passed after ``hermes cron``.

    Returns:
        Tuple of (return code, stdout, stderr).
    """
    process = subprocess.run(
        [HERMES_BIN, "cron", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return process.returncode, process.stdout, process.stderr


# -- subcommands -------------------------------------------------------------

def cmd_backup(args: argparse.Namespace) -> int:
    """Back up the DSH schedule store and record the Hermes job states."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_schedule_store(stamp)
    jobs = load_hermes_jobs()
    state = {
        job_id: {
            "name": job.get("name"),
            "enabled": job.get("enabled"),
            "schedule_display": job.get("schedule_display"),
            "no_agent": job.get("no_agent"),
            "script": job.get("script"),
        }
        for job_id, job in jobs.items()
    }
    out_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "hermes-cron-state-before.json",
    )
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
    log(f"[backup] Hermes job states -> {out_path}")
    for spec in TASK_SPECS:
        job = jobs.get(spec["hermes_id"], {})
        log(f"  {spec['n']}. {spec['hermes_id']}  enabled={job.get('enabled')}  "
            f"cron={job.get('schedule_display')}  {job.get('name')}")
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    """Create or reuse the DSH Session that hosts every migrated task."""
    client = DshClient()
    client.connect()
    existing = find_session(client, SESSION_ID)
    if existing is not None:
        log(f"[session] reusing {SESSION_ID} (cwd={existing.get('cwd')}, "
            f"running={existing.get('running')})")
    else:
        created = client.session_create(SESSION_CWD, session_id=SESSION_ID)
        log(f"[session] created {SESSION_ID}: "
            f"{json.dumps(created, ensure_ascii=False)[:400]}")
    client.session_rename(SESSION_ID, SESSION_TITLE)
    log(f"[session] title set to {SESSION_TITLE}")

    # Unattended delivery must never stop on a human approval prompt, so the
    # session runs with the full-access preset (sandbox danger-full-access +
    # approval never). The switch runs for a reused session too, because the
    # preset is part of the durable session state and must survive a restart.
    current = client.session_permission(SESSION_ID)
    if current != PERMISSION_PRESET:
        catalog = client.permission_catalog()
        available = [option.get("value") for option in catalog.get("options", [])]
        if PERMISSION_PRESET not in available:
            raise RuntimeError(
                f"permission preset {PERMISSION_PRESET!r} is not offered "
                f"(available={available}); refusing to continue"
            )
        result = client.permission_preset(SESSION_ID, PERMISSION_PRESET)
        log(f"[session] permission {current!r} -> {PERMISSION_PRESET!r}: "
            f"{json.dumps(result, ensure_ascii=False)[:300]}")
        current = client.session_permission(SESSION_ID)

    if current != PERMISSION_PRESET:
        raise RuntimeError(
            f"permission preset is {current!r}, expected {PERMISSION_PRESET!r}; "
            f"refusing to continue because unattended delivery would block on approval"
        )

    projections = client.session_projections(SESSION_ID)
    values = projections.get("values", {}) if isinstance(projections, dict) else {}
    log(f"[session] cwd={values.get('workingDirectory')!r} "
        f"agentPreset={values.get('agentPreset')!r} permission={current!r}")
    return 0


def build_create_instruction(spec: Dict[str, Any], prompt: str) -> str:
    """Build the instruction that makes the agent create one schedule row.

    Args:
        spec: Entry of :data:`TASK_SPECS`.
        prompt: Reminder prompt to store on the row.

    Returns:
        The instruction text sent to the agent.
    """
    payload = {
        "title": spec["title"],
        "prompt": prompt,
        "cron": {"expression": spec["cron"], "time_zone": TIME_ZONE},
    }
    return (
        "请调用 schedule_create 工具创建一条定时提醒。\n\n"
        "必须严格按照下面的 JSON 参数调用，不要增删改任何字段，"
        "prompt 文本必须逐字照抄，不要改写、不要精简：\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "要求：\n"
        "1. 只调用一次 schedule_create，参数就是上面这份 JSON\n"
        "2. 调用成功后只回复一行：CREATED <工具返回的 id>\n"
        "3. 不要执行任何其他操作（不要读文件、不要跑命令、不要推送消息）"
    )


def cmd_migrate(args: argparse.Namespace) -> int:
    """Create the eight DSH schedule rows, skipping rows that already exist."""
    client = DshClient()
    client.connect()
    if find_session(client, SESSION_ID) is None:
        log(f"[migrate] session {SESSION_ID} missing, run the 'session' step first")
        return 2
    jobs = load_hermes_jobs()
    failures = 0
    for spec in TASK_SPECS:
        job = jobs.get(spec["hermes_id"])
        if job is None:
            log(f"[migrate] task {spec['n']}: Hermes job {spec['hermes_id']} not found")
            failures += 1
            continue
        folded = catalog_by_folded_title(client)
        row = folded.get(spec["title"].casefold())
        if row is not None:
            if not retitle_row(client, row, spec["title"]):
                failures += 1
            log(f"[migrate] task {spec['n']} {spec['title']}: already present "
                f"(id={row.get('id')}, next={row.get('scheduledAt')}) - skipped")
            continue
        prompt = build_prompt(spec, job)
        instruction = build_create_instruction(spec, prompt)
        log(f"[migrate] task {spec['n']} {spec['title']} "
            f"(cron={spec['cron']}) -> creating via agent")
        try:
            client.session_prompt(
                SESSION_ID,
                instruction,
                request_id=f"migrate-create-{spec['hermes_id']}",
            )
            wait_for_turn_idle(client, SESSION_ID, timeout=args.timeout)
        except (DshError, RuntimeError, TimeoutError) as error:
            log(f"[migrate] task {spec['n']} {spec['title']}: FAILED - {error}")
            failures += 1
            continue
        folded = catalog_by_folded_title(client)
        row = folded.get(spec["title"].casefold())
        if row is not None:
            retitle_row(client, row, spec["title"])
            log(f"[migrate] task {spec['n']} {spec['title']}: created "
                f"(id={row.get('id')}, kind={row.get('kind')}, "
                f"expr={row.get('expression')}, tz={row.get('timeZone')}, "
                f"next={row.get('scheduledAt')})")
        else:
            log(f"[migrate] task {spec['n']} {spec['title']}: agent returned but no row "
                f"appeared in the catalog")
            failures += 1
    log(f"[migrate] done, failures={failures}")
    return 1 if failures else 0


EXPECTED_FIELDS = ("id", "kind", "title", "prompt", "expression", "timeZone", "scheduledAt")


def repair_row_prompt(client: DshClient, row: Dict[str, Any],
                       new_prompt: str) -> bool:
    """Rewrite one row's prompt with a compare-and-set update.

    The update is a compare-and-set against the complete observed record, so
    the captured fields must match what the store currently holds.

    Args:
        client: Connected DSH client.
        row: Catalog row as observed.
        new_prompt: Prompt the row must carry.

    Returns:
        ``True`` when the store now holds ``new_prompt``.
    """
    if row.get("prompt") == new_prompt:
        return True
    expected = {key: row[key] for key in EXPECTED_FIELDS if key in row}
    result = client.schedule_update(
        {
            "id": row["id"],
            "sessionId": row.get("sessionId") or SESSION_ID,
            "expected": expected,
            "prompt": new_prompt,
        }
    )
    return bool(result.get("updated")) if isinstance(result, dict) else False


def cmd_fix_prompts(args: argparse.Namespace) -> int:
    """Rewrite the stored prompts of the eight rows from the current template.

    The rows were created before the ``hermes send`` invocation was corrected:
    the message body was passed with a ``--text`` flag that the Hermes CLI
    does not accept, so every push would have failed with exit code 2. The
    rewrite is a compare-and-set update, so no agent turn is consumed.
    """
    client = DshClient()
    client.connect()
    jobs = load_hermes_jobs()
    folded = catalog_by_folded_title(client)
    failures = 0
    changed = 0
    for spec in TASK_SPECS:
        job = jobs.get(spec["hermes_id"])
        if job is None:
            log(f"[fix] task {spec['n']}: Hermes job {spec['hermes_id']} not found")
            failures += 1
            continue
        row = folded.get(spec["title"].casefold())
        if row is None:
            log(f"[fix] task {spec['n']} {spec['title']}: MISSING in catalog")
            failures += 1
            continue
        want = build_prompt(spec, job)
        if row.get("prompt") == want:
            log(f"[fix] task {spec['n']} {spec['title']}: already current")
            continue
        try:
            ok = repair_row_prompt(client, row, want)
        except DshError as error:
            log(f"[fix] task {spec['n']} {spec['title']}: FAILED - {error}")
            failures += 1
            continue
        if not ok:
            log(f"[fix] task {spec['n']} {spec['title']}: update rejected")
            failures += 1
            continue
        changed += 1
        log(f"[fix] task {spec['n']} {spec['title']}: prompt rewritten "
            f"(id={row.get('id')})")
    log(f"[fix] {changed} row(s) rewritten, failures={failures}")
    return 1 if failures else 0


def cmd_delete_test_rows(args: argparse.Namespace) -> int:
    """Remove the one-shot verification rows that are not part of the eight."""
    client = DshClient()
    client.connect()
    keep = {spec["title"].casefold() for spec in TASK_SPECS}
    removed = 0
    for row in client.catalog():
        title = str(row.get("title"))
        if title.casefold() in keep:
            continue
        if not title.startswith("TSP"):
            continue
        try:
            client.schedule_delete(row.get("sessionId") or SESSION_ID, str(row.get("id")))
        except DshError as error:
            log(f"[cleanup] {title!r}: FAILED - {error}")
            continue
        removed += 1
        log(f"[cleanup] removed {title!r} (id={row.get('id')})")
    log(f"[cleanup] {removed} row(s) removed")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Check every migrated row against the specification table."""
    client = DshClient()
    client.connect()
    jobs = load_hermes_jobs()
    folded = catalog_by_folded_title(client)
    failures = 0
    for spec in TASK_SPECS:
        job = jobs.get(spec["hermes_id"], {})
        row = folded.get(spec["title"].casefold())
        if row is None:
            log(f"[verify] #{spec['n']} {spec['title']}: MISSING")
            failures += 1
            continue
        want_prompt = build_prompt(spec, job)
        checks = {
            "title": row.get("title") == spec["title"],
            "cron": row.get("expression") == spec["cron"],
            "tz": row.get("timeZone") == TIME_ZONE,
            "kind": row.get("kind") == "cron",
            "status": row.get("status") == "active",
            "prompt": row.get("prompt") == want_prompt,
            "session": row.get("sessionId") == SESSION_ID,
        }
        bad = [key for key, value in checks.items() if not value]
        if bad:
            failures += 1
            log(f"[verify] #{spec['n']} {spec['title']}: FAILED {bad} "
                f"(id={row.get('id')})")
        else:
            log(f"[verify] #{spec['n']} {spec['title']}: OK "
                f"(id={row.get('id')}, next={row.get('scheduledAt')})")
    log(f"[verify] {len(TASK_SPECS) - failures}/{len(TASK_SPECS)} rows match the spec")
    return 1 if failures else 0


def cmd_catalog(args: argparse.Namespace) -> int:
    """Print the whole DSH schedule catalog."""
    client = DshClient()
    client.connect()
    rows = client.catalog()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    log(f"[catalog] {len(rows)} row(s)")
    return 0


def cmd_pause_hermes(args: argparse.Namespace) -> int:
    """Pause the eight migrated Hermes cron jobs (keep them resumable)."""
    failures = 0
    for spec in TASK_SPECS:
        code, out, err = hermes_cron("pause", spec["hermes_id"])
        status = "paused" if code == 0 else "FAILED"
        if code != 0:
            failures += 1
        detail = (err or out).strip().splitlines()
        tail = detail[-1] if detail else ""
        log(f"[pause] {spec['n']}. {spec['hermes_id']} -> {status} {tail}")
    code, out, _ = hermes_cron("list")
    if code == 0:
        for line in out.splitlines():
            stripped = line.strip()
            if len(stripped) > 12 and stripped[0].isalnum() and "[" in stripped:
                log("  " + stripped)
    return 1 if failures else 0


def cmd_status(args: argparse.Namespace) -> int:
    """Print a combined DSH/Hermes status summary."""
    client = DshClient()
    client.connect()
    log("=== DSH schedule catalog ===")
    for row in client.catalog():
        log(f"  {row.get('id')}  {row.get('title')}  kind={row.get('kind')}  "
            f"status={row.get('status')}  next={row.get('scheduledAt')}")
    log("=== Hermes cron jobs ===")
    code, out, err = hermes_cron("list")
    if code != 0:
        log(f"  hermes cron list failed: {err.strip()[:300]}")
        return 2
    for line in out.splitlines():
        stripped = line.strip()
        if len(stripped) > 12 and stripped[0].isalnum() and "[" in stripped:
            log("  " + stripped)
    return 0


def cmd_test_task(args: argparse.Namespace) -> int:
    """Create a one-shot verification task that fires shortly from now."""
    client = DshClient()
    client.connect()
    if find_session(client, SESSION_ID) is None:
        log(f"[test] session {SESSION_ID} missing")
        return 2
    fire_at = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + args.minutes * 60))
    if not fire_at[-5] == ":":
        fire_at = fire_at[:-2] + ":" + fire_at[-2:]
    payload = {
        "title": args.title,
        "prompt": args.prompt,
        "at": fire_at,
    }
    instruction = (
        "请调用 schedule_create 工具创建一条定时提醒。\n\n"
        "必须严格按照下面的 JSON 参数调用，不要增删改任何字段：\n\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n\n"
        "要求：\n"
        "1. 只调用一次 schedule_create，参数就是上面这份 JSON\n"
        "2. 调用成功后只回复一行：CREATED <工具返回的 id>\n"
        "3. 不要执行任何其他操作"
    )
    log(f"[test] scheduling one-shot task '{args.title}' at {fire_at}")
    client.session_prompt(SESSION_ID, instruction,
                          request_id=f"migrate-test-{int(time.time())}")
    wait_for_turn_idle(client, SESSION_ID, timeout=args.timeout)
    for row in client.catalog():
        if row.get("title") == args.title:
            log(f"[test] created id={row.get('id')} at={row.get('scheduledAt')}")
            return 0
    log("[test] task was not created")
    return 1


def cmd_delete_task(args: argparse.Namespace) -> int:
    """Delete one schedule row by title."""
    client = DshClient()
    client.connect()
    rows = catalog_by_title(client)
    row = rows.get(args.title)
    if row is None:
        log(f"[delete] no row titled {args.title!r}")
        return 1
    client.schedule_delete(SESSION_ID, str(row.get("id")))
    log(f"[delete] removed {args.title} id={row.get('id')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("backup", help="back up the DSH store and record Hermes states").set_defaults(
        func=cmd_backup)

    session_parser = sub.add_parser("session", help="create or reuse the DSH Session")
    session_parser.set_defaults(func=cmd_session)

    migrate_parser = sub.add_parser("migrate", help="create the eight schedule rows")
    migrate_parser.add_argument("--timeout", type=float, default=900.0,
                                help="seconds to wait for each agent turn")
    migrate_parser.set_defaults(func=cmd_migrate)

    sub.add_parser("catalog", help="print the DSH schedule catalog").set_defaults(
        func=cmd_catalog)

    sub.add_parser("fix-prompts", help="rewrite the eight row prompts from the "
                   "current template").set_defaults(func=cmd_fix_prompts)

    sub.add_parser("cleanup-test-rows", help="remove TSP rows outside the eight"
                   ).set_defaults(func=cmd_delete_test_rows)

    sub.add_parser("verify", help="check the eight rows against the spec").set_defaults(
        func=cmd_verify)
    sub.add_parser("pause-hermes", help="pause the eight Hermes cron jobs").set_defaults(
        func=cmd_pause_hermes)
    sub.add_parser("status", help="print DSH and Hermes status").set_defaults(
        func=cmd_status)

    test_parser = sub.add_parser("test-task", help="create a one-shot verification task")
    test_parser.add_argument("--title", required=True)
    test_parser.add_argument("--prompt", required=True)
    test_parser.add_argument("--minutes", type=float, default=2.0)
    test_parser.add_argument("--timeout", type=float, default=900.0)
    test_parser.set_defaults(func=cmd_test_task)

    delete_parser = sub.add_parser("delete-task", help="delete one schedule row by title")
    delete_parser.add_argument("--title", required=True)
    delete_parser.set_defaults(func=cmd_delete_task)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
