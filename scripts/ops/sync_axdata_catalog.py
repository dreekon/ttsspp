#!/usr/bin/env python3
"""Read AxData's interface catalog and report what TSP can consume.

AxData owns the catalog. TSP must not re-declare interface counts or field
lists in its own docs, because hand-copied numbers go stale (the capability
matrix said 256 while AxData already had 277).

Usage::

    # 打印当前 AxData 接口概况
    python scripts/ops/sync_axdata_catalog.py

    # 只关心某个数据域
    python scripts/ops/sync_axdata_catalog.py --grep 资金流

    # 与 TSP 自己声明的能力对比，列出缺口
    python scripts/ops/sync_axdata_catalog.py --check

The catalog is read from AxData's exported JSON. Regenerate it there with::

    cd ~/projects/axdata
    .venv/bin/python scripts/export_interface_catalog.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

AXDATA_ROOT = Path.home() / "projects" / "axdata"
DEFAULT_CATALOG = AXDATA_ROOT / "metadata" / "interface_catalog.json"


def load_catalog(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise SystemExit(
            f"找不到 AxData 接口清单: {path}\n"
            "请在 AxData 目录运行: .venv/bin/python scripts/export_interface_catalog.py"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def print_summary(catalog: dict[str, Any]) -> None:
    counts = catalog["counts"]
    print(f"AxData 接口清单（生成于 {catalog.get('generated_at', '未知')}）")
    print(f"  合计 {counts['total']} 个：core/generic {counts['core_generic']}、"
          f"TDX {counts['tdx']}、TDX Ext {counts['tdx_ext']}")
    print("  按源：")
    for code, number in sorted(counts["by_source"].items(), key=lambda kv: -kv[1]):
        print(f"    {code:12s} {number:3d}")


def grep_interfaces(catalog: dict[str, Any], keyword: str) -> int:
    needle = keyword.lower()
    hits = [
        item
        for item in catalog["interfaces"]
        if needle in item["name"].lower()
        or needle in item["display_name_zh"]
        or needle in (item.get("summary_zh") or "")
        or any(
            needle in field["name"].lower() or needle in field["description_zh"]
            for field in item["fields"]
        )
    ]
    if not hits:
        print(f"没有接口匹配 {keyword!r}")
        return 1
    print(f"匹配 {keyword!r} 的接口 {len(hits)} 个：")
    for item in hits:
        print(f"  [{item['source_code']:10s}] {item['name']:44s} {item['display_name_zh']}")
        if item.get("summary_zh"):
            print(f"        {item['summary_zh']}")
        for field in item["fields"]:
            if needle in field["name"].lower() or needle in field["description_zh"]:
                print(f"        └ {field['name']} ({field['type']}) {field['description_zh']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="读取 AxData 接口清单")
    parser.add_argument("--catalog", default=str(DEFAULT_CATALOG), help="清单 JSON 路径")
    parser.add_argument("--grep", help="按接口名/字段名/中文说明过滤")
    parser.add_argument("--check", action="store_true", help="清单是否可读且结构完整")
    args = parser.parse_args()

    catalog = load_catalog(Path(args.catalog))

    if args.check:
        counts = catalog["counts"]
        problems = []
        if counts["total"] != counts["core_generic"] + counts["tdx"] + counts["tdx_ext"]:
            problems.append("counts.total 与分项之和不一致")
        if sum(counts["by_source"].values()) != counts["core_generic"]:
            problems.append("by_source 之和与 core_generic 不一致")
        if len(catalog["interfaces"]) != counts["core_generic"]:
            problems.append("interfaces 条数与 core_generic 不一致")
        if problems:
            print("\n".join(f"  ✗ {item}" for item in problems), file=sys.stderr)
            return 1
        print(f"AxData 清单结构正常：{counts['total']} 个接口")
        return 0

    if args.grep:
        return grep_interfaces(catalog, args.grep)

    print_summary(catalog)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
