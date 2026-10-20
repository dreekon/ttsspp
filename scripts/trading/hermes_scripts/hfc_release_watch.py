#!/usr/bin/env python3
"""HFC (hermes-feishu-streaming-card) release watcher.

Detects a new release that may fix issue #288 (exact-base anchor drift on
Hermes main). Prints non-empty stdout ONLY when an upgrade-worthy release is
found, so a no_agent cron delivers nothing on quiet days.

Usage: run directly (prints) or via cron no_agent.
"""
import json
import ssl
import sys
import urllib.request
from datetime import datetime, timezone

REPO = "baileyh8/hermes-feishu-streaming-card"
CURRENT_TAG = "v4.4.5"          # installed version
BLOCKING_ISSUE = 288            # exact-base anchor drift on Hermes 0.21.1 main
UA = "hermes-hfc-release-watch"


def _get(url: str, timeout: int = 20):
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _version_key(tag: str) -> tuple:
    # "v4.4.5" -> (4, 4, 5); anything unparseable sorts below v4.4.5
    try:
        return tuple(int(x) for x in tag.lstrip("vV").split(".")[:3])
    except Exception:
        return (0, 0, 0)


def main() -> int:
    try:
        releases = _get(f"https://api.github.com/repos/{REPO}/releases?per_page=5")
    except Exception as exc:
        print(f"[hfc-watch] GitHub API failed: {exc}")
        return 1

    if not isinstance(releases, list) or not releases:
        print("[hfc-watch] No releases found (API shape unexpected)")
        return 1

    newer = []
    for rel in releases:
        tag = rel.get("tag_name", "")
        if tag and _version_key(tag) > _version_key(CURRENT_TAG) and not rel.get("draft"):
            newer.append((tag, rel.get("published_at", ""), (rel.get("body") or "")[:200]))

    if not newer:
        return 0  # quiet: no upgrade available

    lines = [f"HFC 有新版本发布，可修复飞书卡片与 Hermes 0.21.1 的兼容问题（issue #{BLOCKING_ISSUE}）："]
    for tag, published, body in newer[:3]:
        lines.append(f"• {tag} ({published[:10]}) — {body.splitlines()[0][:80] if body else 'no notes'}")
    lines.append("处理：备份补丁→hermes update→uv pip install 新tag→重打hook→重启gateway。")
    lines.append("或直接说：升级HFC修复飞书卡片")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
