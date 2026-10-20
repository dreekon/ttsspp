#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 采集脚本共用写入层。

把原 DuckDB SQL 的 INSERT OR REPLACE 语义映射到 LGDB mset：
- key 严格按 scripts/lgdb_schema.py 的 CUSTOM_TABLES 结构生成；
- mset 按 key 覆盖，天然幂等，适合断点续跑；
- 批量写入走远端 SDK pipe.mset，不在本机逐条 set；
- 全表 count 一律用 LGDB len，避免 keys/vals 对深层表可能返回空。
"""
import re
import time
from typing import Any, Dict, Iterable, List, Optional

import requests

from lgdb_client import LgdbClient, LgdbError
from lgdb_schema import CUSTOM_TABLES, LgdbTable


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def spec_for(duckdb_table: str) -> LgdbTable:
    """按 DuckDB 表名找 LGDB 表定义。"""
    matches = [t for t in CUSTOM_TABLES if t.duckdb_table == duckdb_table]
    if not matches:
        raise ValueError("lgdb_schema 未定义 DuckDB 表: {0}".format(duckdb_table))
    return matches[0]


def clean_key_text(value: Any) -> str:
    text = str(value)
    text = _CONTROL_RE.sub("", text)
    # LGDB 远端 SDK / HTTP key 路径实测会把 + 落成空格；写读 key 必须同一规则。
    return text.replace("+", " ")


def make_keys(spec: LgdbTable, value: Dict[str, Any]) -> List[str]:
    """按 schema key_fields 生成最多两层 key。"""
    level_parts: List[str] = []
    for key_part in spec.key_fields:
        if ":" in key_part:
            for field in key_part.split(":"):
                if field not in value:
                    raise ValueError(
                        "key 字段缺失 {0}: {1}".format(field, spec.duckdb_table)
                    )
                level_parts.append(clean_key_text(value[field]))
        else:
            if key_part not in value:
                raise ValueError(
                    "key 字段缺失 {0}: {1}".format(key_part, spec.duckdb_table)
                )
            level_parts.append(clean_key_text(value[key_part]))
    if not level_parts:
        raise ValueError("表未定义 key: {0}".format(spec.duckdb_table))
    if len(level_parts) == 1:
        return level_parts
    return [level_parts[0], ":".join(level_parts[1:])]


def build_entry(spec: LgdbTable, row: Dict[str, Any]) -> Dict[str, Any]:
    """把采集行投影为 LGDB 表字段，并生成 mset entry。"""
    value = {
        field: _normalize_value(row.get(field))
        for field in spec.fields
    }
    keys = make_keys(spec, value)
    return {
        "table": spec.lgdb_name,
        "keys": keys,
        "value": value,
    }


def _normalize_value(value: Any) -> Any:
    """把 pandas/numpy 标量转回 Python JSON 类型，避免被 json.dumps 转成字符串。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _normalize_value(item())
        except (TypeError, ValueError):
            pass
    if isinstance(value, dict):
        return {str(k): _normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_value(v) for v in value]
    return str(value)


def build_entries(spec: LgdbTable, rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [build_entry(spec, row) for row in rows]


def _count_mset_result(result: Any) -> Optional[int]:
    """把 mset 返回值解析为「本次处理的条数」，无法判定时返回 None。

    stockdb SDK 的 pipe.do() 返回形态不稳定（实测 fnos-z5 pybao）：
      - 单条：int 1
      - 多条：字符串化的逐条结果列表，如 15 条 -> "[\\x01,\\x01,...]"（字符串长度 31）
    对字符串直接取 len() 得到的是字符数而非条数，这正是
    "mset 返回条数异常: 31 != 15" 误报的来源（31 = 2*15+1）。
    """
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return result
    if isinstance(result, (list, tuple)):
        return len(result)
    if isinstance(result, str):
        text = result.strip()
        if not text:
            return None
        if text.startswith("[") and text.endswith("]"):
            inner = text[1:-1]
            if not inner.strip():
                return 0
            depth = 0
            count = 1
            for ch in inner:
                if ch in "[{":
                    depth += 1
                elif ch in "]}":
                    depth -= 1
                elif ch == "," and depth == 0:
                    count += 1
            return count
    return None


def write_rows(
    client: LgdbClient,
    spec: LgdbTable,
    rows: Iterable[Dict[str, Any]],
    dry_run: bool = False,
    batch_size: int = 200,
    max_retries: int = 3,
) -> int:
    """m set 批量写 LGDB，返回实际写入条数；dry_run 不调用 mset。"""
    entries = build_entries(spec, rows)
    if not entries:
        print("  {0}: 无数据, 跳过".format(spec.lgdb_name))
        return 0
    if dry_run:
        print(
            "  {0}: DRY-RUN 将写 {1} 条到 LGDB {2}".format(
                spec.duckdb_table, len(entries), spec.lgdb_name
            )
        )
        return 0

    written = 0
    for start in range(0, len(entries), batch_size):
        batch = entries[start:start + batch_size]
        last_error: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                result = client.mset(batch)
                result_count = _count_mset_result(result)
                if result_count is None:
                    print(
                        "  {0}: mset 返回无法解析条数({1!r}), 跳过条数校验".format(
                            spec.lgdb_name, result
                        )
                    )
                elif result_count != len(batch):
                    raise LgdbError(
                        "mset 返回条数异常: {0} != {1}".format(result_count, len(batch))
                    )
                written += len(batch)
                break
            except (LgdbError, ValueError) as exc:
                last_error = exc
                if attempt >= max_retries:
                    raise
                print(
                    "  {0}: mset 批写入失败，第 {1} 次重试: {2}".format(
                        spec.lgdb_name, attempt + 1, exc
                    )
                )
                time.sleep(2 * (attempt + 1))
        if last_error and written == 0:
            raise last_error
    print(
        "  {0}: 写入 {1} 条到 LGDB {2}".format(
            spec.duckdb_table, written, spec.lgdb_name
        )
    )
    return written


def lgdb_len(client: LgdbClient, table: str) -> int:
    """LGDB 全表 count，按迁移踩坑固定用 len。"""
    try:
        return int(client._http("len", table, []))
    except (TypeError, ValueError) as exc:
        raise LgdbError(
            "LGDB len 无法解析 table={0}: {1!r}".format(table, exc)
        ) from exc


def lgdb_keys(client: LgdbClient, table: str) -> List[str]:
    """枚举 table:* key 路径；仅在需要读 key 历史时使用。"""
    resp = requests.get(
        client.url,
        # json=1 必须：.15 服务端 keys 默认返回 msgpack（.10 旧版默认 JSON），2026-10-15 实测
        params={"cmd": "keys", "t": table + ":*", "json": "1"},
        timeout=client.http_timeout,
    )
    if resp.status_code != 200:
        raise LgdbError(
            "LGDB HTTP {0} cmd=keys table={1}: {2}".format(
                resp.status_code, table, resp.text[:300]
            )
        )
    try:
        result = resp.json()
    except ValueError as exc:
        raise LgdbError(
            "LGDB HTTP bad JSON cmd=keys table={0}: {1}".format(table, exc)
        ) from exc
    if not isinstance(result, list):
        raise LgdbError("LGDB keys 返回非列表: {0}".format(table))
    return result


def latest_first_key(client: LgdbClient, table: str) -> Optional[str]:
    """从 key 路径回读第一层 key 的最大值，用于单 date key 的断点。"""
    prefix = table + ":"
    paths = [
        p for p in lgdb_keys(client, table)
        if isinstance(p, str) and p.startswith(prefix)
    ]
    if not paths:
        return None
    anchors = []
    for path in paths:
        suffix = path[len(prefix):]
        if ":" in suffix:
            anchors.append(suffix.split(":", 1)[0])
        else:
            anchors.append(suffix)
    return max(anchors) if anchors else None


def get_present(client: LgdbClient, table: str, *keys) -> bool:
    """精确读 key 是否存在；LGDB 缺 key 返回 []/None。"""
    value = client.get(table, *keys)
    return value not in (None, [])
