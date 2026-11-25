#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导出 AxData 的**全部能力**为一份人/agent 可读快照。

## 为什么需要这个脚本

AxData 的能力分散在 6 个端点里，**光看表名会漏掉大量关键信息**：

| 端点 | 给什么 | 漏看的代价 |
| :--- | :--- | :--- |
| `/v1/tables` | 表名清单 | 只知道有 17 张表，不知道字段/单位/已知坑 |
| `/v1/tables/{table}` | **完整字段 + 单位 + 长描述** | 关键事实全在描述里，不读就会误判 |
| `/v1/request/interfaces` | 289 个上游接口（未入库的原始能力） | 以为「AxData 只有 17 张表」，实际能拉 289 种 |
| `/v1/data/datasets` | 采集器/数据集清单 | 不知道哪些是独立采集器 |
| `/v1/downloaders` | 下载器清单 | — |
| `/v1/trade-calendar/cache` | 日历缓存 | — |

**2026-11-25 的教训**：判断「哪些指数是债券指数」时，因为只查了 `/v1/tables` 和
`stock_basic_exchange`，漏掉了 `index_daily` 的 `vol` 字段描述里**明确列出的 15 只
债券指数代码**，绕了很远的路。字段描述里往往写着「已知口径差异」「恒为 0」「不支持」
这类决定性信息 —— 它们不在表名里，也不在数据样本里。

## 用法

    python scripts/ops/dump_axdata_capabilities.py            # 写 docs/axdata-capability-snapshot.md
    python scripts/ops/dump_axdata_capabilities.py --stdout    # 只打印不写盘
    python scripts/ops/dump_axdata_capabilities.py --table index_daily   # 只看一张表

依赖：只用标准库（urllib），不需要 httpx。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE_URL = "http://127.0.0.1:8666"
TIMEOUT_S = 30.0


def _get(path: str):
    """GET 一个 JSON 端点；失败返回 None（能力导出不该因单个端点挂掉而中断）。"""
    try:
        with urllib.request.urlopen(f"{BASE_URL}{path}", timeout=TIMEOUT_S) as resp:  # noqa: S310 — 固定回环地址
            payload = json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"[warn] {path} 拉取失败: {exc}", file=sys.stderr)
        return None
    return payload.get("data") if isinstance(payload, dict) else payload


def _fmt_field(field: dict) -> str:
    """渲染一个字段：名称、类型、单位、描述、别名。描述是重点。"""
    lines = []
    unit = field.get("unit")
    unit_txt = f" · 单位 `{unit}`" if unit else ""
    alias = field.get("aliases") or []
    alias_txt = f" · 别名 {alias}" if alias else ""
    nullable = "" if field.get("nullable", True) else " · 非空"
    lines.append(f"- `{field['name']}` ({field.get('dtype')}){unit_txt}{nullable}{alias_txt}")
    desc = field.get("description_zh") or field.get("description") or ""
    if desc:
        # 描述可能很长（index_daily.vol 就有上千字），保留全文 —— 关键事实都在里面
        for para in str(desc).split("\n"):
            if para.strip():
                lines.append(f"  - {para.strip()}")
    return "\n".join(lines)


def render_table(table: str) -> str:
    detail = _get(f"/v1/tables/{table}")
    if not detail:
        return f"### `{table}`\n\n（无法获取详情）\n"

    out = [f"### `{table}` — {detail.get('display_name_zh') or ''}", ""]
    meta_bits = []
    if detail.get("interface_group"):
        meta_bits.append(f"分组：{detail['interface_group']}")
    if detail.get("status"):
        meta_bits.append(f"状态：{detail['status']}")
    if detail.get("primary_key"):
        meta_bits.append(f"主键：`{detail['primary_key']}`")
    if detail.get("date_field"):
        meta_bits.append(f"日期字段：`{detail['date_field']}`")
    if meta_bits:
        out.append(" · ".join(meta_bits))
        out.append("")

    desc = detail.get("description_zh") or detail.get("description")
    if desc:
        out.append(f"**说明**：{str(desc).strip()}")
        out.append("")

    unsupported = detail.get("unsupported_symbols")
    if unsupported:
        out.append(f"**不支持的代码**（查这些会返回空，不是丢数）：`{unsupported}`")
        out.append("")

    fields = detail.get("fields") or []
    if fields:
        out.append(f"**字段（{len(fields)} 个）**：")
        out.append("")
        for f in fields:
            out.append(_fmt_field(f))
        out.append("")
    return "\n".join(out)


def build(*, only_table: str | None = None) -> str:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        "# AxData 能力快照",
        "",
        f"> 生成时间：{stamp} · 来源：{BASE_URL}",
        "> 本文件由 `scripts/ops/dump_axdata_capabilities.py` 自动生成，**不要手改**。",
        "",
        "## 怎么用这份快照",
        "",
        "1. 先看「入库表」找有没有现成的表 —— 直接 `/v1/query` 就能查。",
        "2. 再看「上游接口」找有没有未入库的原始能力 —— 走 `/v1/request/{interface}`。",
        "3. **字段描述必须读**：已知口径差异（源间 vol 差 3~5%）、恒为零的列（债券指数 vol/amount）、"
        "不支持的代码，都只写在描述里，表名和样本数据都看不出来。",
        "",
        "## 一、入库表（`/v1/query` 可查）",
        "",
    ]
    tables = _get("/v1/tables")
    if not tables:
        lines.append("（无法获取表清单）")
    else:
        lines.append(f"共 **{len(tables)}** 张：")
        lines.append("")
        lines.extend(f"- `{t}`" for t in tables)
        lines.append("")

        targets = [only_table] if only_table else tables
        lines.append("## 二、逐表字段与口径")
        lines.append("")
        for t in targets:
            lines.append(render_table(t))

    if only_table:
        return "\n".join(lines)

    # 上游接口：AxData 真正的能力面（289 个，远多于 17 张表）
    lines.append("## 三、上游接口（`/v1/request/{interface_name}`，未入库的原始能力）")
    lines.append("")
    interfaces = _get("/v1/request/interfaces")
    if not interfaces:
        lines.append("（无法获取接口清单）")
    else:
        lines.append(f"共 **{len(interfaces)}** 个。已入库的表只是其中一小部分。")
        lines.append("")
        by_cat: dict[str, list[dict]] = {}
        for it in interfaces:
            by_cat.setdefault(it.get("category") or "未分类", []).append(it)
        for cat in sorted(by_cat):
            lines.append(f"### {cat}（{len(by_cat[cat])} 个）")
            lines.append("")
            for it in sorted(by_cat[cat], key=lambda x: x.get("name") or ""):
                name = it.get("name")
                label = it.get("display_name_zh") or ""
                src = it.get("source_name_zh") or it.get("source_code") or ""
                lines.append(f"- `{name}` — {label}（{src}）")
            lines.append("")

    # 数据集 / 采集器
    lines.append("## 四、采集器与数据集（`/v1/data/datasets`）")
    lines.append("")
    datasets = _get("/v1/data/datasets")
    if datasets:
        for ds in datasets:
            if isinstance(ds, dict):
                lines.append(
                    f"- `{ds.get('dataset')}` — {ds.get('display_name_zh') or ''}"
                    f"（采集器 `{ds.get('interface_name')}`）"
                )
    else:
        lines.append("（无法获取）")
    lines.append("")

    lines.append("## 五、下载器（`/v1/downloaders`）")
    lines.append("")
    downloaders = _get("/v1/downloaders")
    if downloaders:
        for dl in downloaders:
            if isinstance(dl, dict):
                lines.append(f"- `{dl.get('interface_name') or dl.get('name')}` — {dl.get('display_name_zh') or ''}")
    else:
        lines.append("（无法获取）")
    lines.append("")

    lines.append("## 六、交易日历缓存（`/v1/trade-calendar/cache`）")
    lines.append("")
    cal = _get("/v1/trade-calendar/cache")
    if cal:
        lines.append("```json")
        lines.append(json.dumps(cal, ensure_ascii=False, indent=2)[:2000])
        lines.append("```")
    else:
        lines.append("（无法获取）")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 AxData 全量能力快照")
    ap.add_argument("--stdout", action="store_true", help="只打印，不写盘")
    ap.add_argument("--table", default=None, help="只导出指定表的详细字段")
    ap.add_argument("--out", default=str(ROOT / "docs" / "axdata-capability-snapshot.md"),
                    help="输出路径")
    args = ap.parse_args()

    content = build(only_table=args.table)
    if args.stdout:
        print(content)
        return 0
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    print(f"[ok] 已写入 {out}（{len(content)} 字符）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
