"""TradingAgents 上游更新检查 (WorkBuddy/Hermes「TradingAgents每日更新检查」搬迁)。

原实现: WorkBuddy 自动化 + Hermes cron 每日 02:00 执行
        /Users/admin/projects/trading/scripts/check_update.sh
        —— 该目录已于 2026-10 删除, 两条旧任务长期 126/失败。
现实现: 直接对仓库做 git fetch + 比较, 不依赖任何外部脚本。

仓库: /Users/admin/projects/trading-agents (origin = TradingAgents-astock)
行为: 有上游提交 → 推 wb_tasks 看板; 无更新 → 仅写日志（不刷空报告）。
"""
from __future__ import annotations

import logging
import os
import subprocess
from datetime import datetime

logger = logging.getLogger(__name__)

REPO = os.environ.get("TRADINGAGENTS_REPO", "/Users/admin/projects/trading-agents")
_GIT_TIMEOUT = 120


def _git(*args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", "-C", REPO, *args],
        capture_output=True, text=True, timeout=_GIT_TIMEOUT,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, out.strip()


def check_update() -> dict:
    """fetch 远端并比较当前分支; 返回状态字典。"""
    if not os.path.isdir(os.path.join(REPO, ".git")):
        logger.warning("TradingAgents 仓库不存在: %s", REPO)
        return {"ok": False, "reason": "repo_missing", "repo": REPO}

    rc, branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0:
        return {"ok": False, "reason": f"git_error: {branch[:200]}"}
    branch = branch or "main"

    rc, out = _git("fetch", "--quiet", "origin")
    if rc != 0:
        # 网络问题不应误报"无更新"
        logger.warning("TradingAgents fetch 失败: %s", out[:300])
        return {"ok": False, "reason": f"fetch_failed: {out[:200]}"}

    upstream = f"origin/{branch}"
    rc, _ = _git("rev-parse", "--verify", upstream)
    if rc != 0:
        upstream = "origin/main"

    rc, count = _git("rev-list", "--count", f"HEAD..{upstream}")
    if rc != 0:
        return {"ok": False, "reason": f"rev_list_failed: {count[:200]}"}
    try:
        n = int(count.strip() or "0")
    except ValueError:
        return {"ok": False, "reason": f"bad_count: {count[:100]}"}

    if n == 0:
        logger.info("TradingAgents 无更新 (%s)", branch)
        return {"ok": True, "updated": False, "branch": branch, "behind": 0}

    rc, log = _git("log", "--oneline", "--no-decorate", f"HEAD..{upstream}", "-10")
    rc2, head = _git("log", "-1", "--pretty=%h %s", upstream)
    lines = log.splitlines() if rc == 0 else []

    today = datetime.now().strftime("%Y-%m-%d")
    body = [
        f"## TradingAgents 上游更新 {today}",
        "",
        f"- 仓库：`{REPO}`",
        f"- 分支：`{branch}` → `{upstream}`",
        f"- 落后：**{n} 个提交**",
        f"- 远端最新：`{head}`" if rc2 == 0 else "",
        "",
        "### 最近提交",
        *[f"- `{x}`" for x in lines],
        "",
        "升级方式（确认无本地改动后）：",
        "```bash",
        f"cd {REPO} && git pull --ff-only",
        "```",
    ]
    content = "\n".join([x for x in body if x is not None])

    try:
        from app.services.news_analysis import _push_wb
        _push_wb(f"TradingAgents 上游更新 {today}（落后 {n} 个提交）", content)
    except Exception as e:  # noqa: BLE001
        logger.debug("wb push 失败: %s", e)

    logger.info("TradingAgents 落后 %d 个提交 -> %s", n, head)
    return {"ok": True, "updated": True, "branch": branch, "behind": n, "head": head}


def run_tradingagents_check() -> None:
    """scheduler 入口（同步）。"""
    try:
        logger.info("tradingagents check: %s", check_update())
    except Exception as e:  # noqa: BLE001
        logger.warning("tradingagents check failed: %s", e)


if __name__ == "__main__":
    print(check_update())
