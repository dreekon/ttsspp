#!/usr/bin/env python3
"""打印当前生效的数据源路由（唯一口径：data/user_data/preferences.json）。

输出形如 `daily=axdata;realtime=axdata;...`，与 `docs/agent-facts.yaml` 的
`data_source.routing.probe_values.value` 必须逐字一致 —— 改数据源后先跑本脚本
再改文档，避免 AGENTS.md / agent-facts 再次与实况脱节（2026-11-09 切 axdata
时漏改文档即此坑）。

用法:
  python scripts/ops/probe_data_routing.py            # 打印路由
  python scripts/ops/probe_data_routing.py --check     # 与 agent-facts 比对, 不一致退出码 1
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PREFS = ROOT / "data" / "user_data" / "preferences.json"
FACTS = ROOT / "docs" / "agent-facts.yaml"

# 只报这七项：adj_factor 在 preferences 里并无独立键（复权随 daily 路由），
# 列在保留名单里是为了历史兼容，不会出现在输出中。
KEYS = ("daily", "adj_factor", "realtime", "financial", "minute", "full_minute", "depth5")


def routing(prefs_path: Path = PREFS) -> str:
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    return ";".join(
        f"{key}={prefs[field]}"
        for key, field in ((k, f"{k}_data_provider") for k in KEYS)
        if field in prefs
    )


def facts_value(facts_path: Path = FACTS) -> str | None:
    match = re.search(
        r"data_source\.routing\.probe_values:.*?value:\s*\"([^\"]*)\"",
        facts_path.read_text(encoding="utf-8"),
        re.S,
    )
    return match.group(1) if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="与 agent-facts 比对，不一致返回 1")
    args = parser.parse_args()

    actual = routing()
    print(actual)
    if not args.check:
        return 0
    expected = facts_value()
    if expected != actual:
        print(f"不一致: agent-facts={expected!r} 实际={actual!r}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
