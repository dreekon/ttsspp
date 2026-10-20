#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 全量历史数据 backfill。

从远程 StockDB/DuckDB(10.10.10.10:8000 /api/sql) 读取 11 张自定义表，
按 scripts/lgdb_schema.py 的 key 结构组装 mset 批量写入 LGDB
(10.10.10.10:7899)。写入复用 scripts/lgdb_client.py 的 pipe.mset 封装。

特性：
  - 默认迁移全部 11 张表；--table 可指定单表（DuckDB 表名或 LGDB 表名）
  - 幂等：写入前用 LGDB keys 枚举已存在 key，只补缺失记录
  - 每表写入后回读 count，并对比 DuckDB count + max(anchor)，不一致以 [FAIL] 输出
  - mset 按批写入（默认 500 条/批），避免单次 SSH 超时；超时/异常可自动重试

运行：
  scripts/.venv/bin/python scripts/backfill_lgdb.py --dry-run
  scripts/.venv/bin/python scripts/backfill_lgdb.py
  scripts/.venv/bin/python scripts/backfill_lgdb.py --table daily_sentiment
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()

import argparse
import json
import logging
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import setup_logging
from lgdb_client import LGDB_URL, LgdbClient, LgdbError
from lgdb_schema import CUSTOM_TABLES, LgdbTable
from stockdb_client import stockdb_sql


LOG_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/logs")
STOCKDB_SOURCE = "http://10.10.10.10:8000/api/sql"
USER_LEDGER = "user_account_ledger"
NO_DATE_KEY = {"同花顺自选"}

logger = logging.getLogger(__name__)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class BackfillError(RuntimeError):
    """backfill 可识别错误。"""


def _select_specs(table: Optional[str]) -> List[LgdbTable]:
    if not table:
        return list(CUSTOM_TABLES)
    matched = [t for t in CUSTOM_TABLES
               if t.duckdb_table == table or t.lgdb_name == table]
    if not matched:
        raise BackfillError("未知表: {0}".format(table))
    return matched


def _int_value(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BackfillError("LGDB 返回 count 无法解析: {0!r}".format(value))


def source_stats(duckdb_table: str, sql_timeout: float) -> Dict[str, Any]:
    """从远程 StockDB 取 count/min/max，anchor 列按表适配。"""
    if duckdb_table == "ths_big_order_flow":
        anchor_col = "ts"
    elif duckdb_table == "ths_watchlist":
        anchor_col = "updated_at"
    else:
        anchor_col = "date"

    sql = (
        "SELECT COUNT(*) AS cnt, "
        "MAX({0}) AS max_anchor, MIN({0}) AS min_anchor "
        "FROM {1}".format(anchor_col, duckdb_table)
    )
    data = stockdb_sql(sql, max_rows=10, timeout=sql_timeout)
    if not data.get("ok") or not data.get("rows"):
        raise BackfillError(
            "获取源表统计失败: {0} source={1}".format(duckdb_table, STOCKDB_SOURCE)
        )
    cnt, max_anchor, min_anchor = data["rows"][0]
    return {
        "count": _int_value(cnt),
        "anchor_col": anchor_col,
        "max": max_anchor,
        "min": min_anchor,
    }


def fetch_source_rows(
    spec: LgdbTable,
    max_rows: int,
    sql_timeout: float,
) -> Tuple[List[str], List[List[Any]]]:
    """读取源表全量行；资金流水按 rowid 顺序保留原导入顺序。"""
    order_sql = ""
    if spec.duckdb_table == USER_LEDGER:
        # 资金流水无业务主键，seq 按 rowid 顺序生成，必须保持源表导入顺序。
        order_sql = " ORDER BY rowid"
    sql = "SELECT * FROM {0}{1}".format(spec.duckdb_table, order_sql)
    data = stockdb_sql(sql, max_rows=max_rows, timeout=sql_timeout)
    if not data.get("ok"):
        raise BackfillError(
            "读取源表失败: {0} source={1}".format(
                spec.duckdb_table, STOCKDB_SOURCE
            )
        )
    columns = list(data.get("columns") or [])
    rows = data.get("rows") or []
    if not columns:
        raise BackfillError(
            "源表无字段信息: {0} source={1}".format(
                spec.duckdb_table, STOCKDB_SOURCE
            )
        )
    row_count = data.get("row_count")
    if row_count is not None:
        try:
            if int(row_count) != len(rows):
                raise BackfillError(
                    "源表响应 row_count={0} 实际行数={1}: {2}".format(
                        row_count, len(rows), spec.duckdb_table
                    )
                )
        except (TypeError, ValueError):
            pass
    return columns, rows


def row_to_value(spec: LgdbTable, row: List[Any], columns: List[str],
                 seq: int) -> Dict[str, Any]:
    """按 schema 字段投影，特殊表补充 seq。"""
    if spec.duckdb_table == USER_LEDGER:
        source_fields = tuple(f for f in spec.fields if f != "seq")
    else:
        source_fields = spec.fields

    col_index = {name: i for i, name in enumerate(columns)}
    missing = [f for f in source_fields if f not in col_index]
    if missing:
        raise BackfillError(
            "源表缺少 schema 字段 {0}: {1}".format(missing, spec.duckdb_table)
        )

    value = {field: row[col_index[field]] for field in source_fields}
    if spec.duckdb_table == USER_LEDGER:
        value["seq"] = seq
    key_value_fields = set()
    for key_part in spec.key_fields:
        key_value_fields.update(key_part.split(":"))
    for field in key_value_fields:
        if field in value and isinstance(value[field], str):
            cleaned = _CONTROL_RE.sub("", value[field])
            if cleaned != value[field]:
                logger.warning(
                    "源表 %s 字段 %s 含控制字符，LGDB 值已清理",
                    spec.duckdb_table,
                    field,
                )
                value[field] = cleaned
    return value


def clean_key_text(value: Any) -> str:
    text = str(value)
    text = _CONTROL_RE.sub("", text)
    # LGDB 远端 SDK / HTTP key 路径实测会把 + 落成空格；
    # 构造 key 时按同一规则归一化，避免断点续跑把已存在记录误判为缺失。
    return text.replace("+", " ")


def make_keys(spec: LgdbTable, value: Dict[str, Any]) -> List[str]:
    """展开 schema key_fields，超过两列时压缩到第二层 key。"""
    level_parts: List[str] = []
    for key_part in spec.key_fields:
        if ":" in key_part:
            for field in key_part.split(":"):
                if field not in value:
                    raise BackfillError(
                        "key 字段缺失 {0}: {1}".format(field, spec.duckdb_table)
                    )
                level_parts.append(clean_key_text(value[field]))
        else:
            if key_part not in value:
                raise BackfillError(
                    "key 字段缺失 {0}: {1}".format(key_part, spec.duckdb_table)
                )
            level_parts.append(clean_key_text(value[key_part]))

    if not level_parts:
        raise BackfillError("表未定义 key: {0}".format(spec.duckdb_table))
    if len(level_parts) == 1:
        return level_parts
    return [level_parts[0], ":".join(level_parts[1:])]


def key_path(spec: LgdbTable, keys: List[str]) -> str:
    return spec.lgdb_name + ":" + ":".join(keys)


def build_entry(spec: LgdbTable, value: Dict[str, Any]) -> Dict[str, Any]:
    keys = make_keys(spec, value)
    return {
        "_key_path": key_path(spec, keys),
        "table": spec.lgdb_name,
        "keys": keys,
        "value": value,
    }


def lgdb_len(client: LgdbClient, table: str) -> int:
    return _int_value(client._http("len", table, []))


def lgdb_keys(client: LgdbClient, table: str) -> List[str]:
    """枚举 table:* 的 key 路径。

    LGDB 服务端不会转义 key 中的控制字符，requests 的严格 JSON 解析会失败；
    这里用 strict=False 读取原始响应，兼容源数据里残留的不可见字符。
    """
    params = {"cmd": "keys", "t": table + ":*"}
    try:
        resp = requests.get(LGDB_URL, params=params, timeout=client.http_timeout)
    except requests.exceptions.RequestException as exc:
        raise LgdbError(
            "LGDB HTTP keys failed table={0}: {1}".format(table, exc)
        ) from exc
    if resp.status_code != 200:
        raise LgdbError(
            "LGDB HTTP {0} cmd=keys table={1}: {2}".format(
                resp.status_code, table, resp.text[:300]
            )
        )
    try:
        result = json.loads(resp.text, strict=False)
    except ValueError as exc:
        raise LgdbError(
            "LGDB HTTP bad JSON cmd=keys table={0}: {1}".format(table, exc)
        ) from exc
    if not isinstance(result, list):
        raise BackfillError("LGDB keys 返回非列表: {0}".format(table))
    return result


def existing_key_set(client: LgdbClient, spec: LgdbTable) -> Set[str]:
    raw_paths = lgdb_keys(client, spec.lgdb_name)
    prefix = spec.lgdb_name + ":"
    paths = {
        path for path in raw_paths
        if isinstance(path, str) and path.startswith(prefix)
    }
    total = lgdb_len(client, spec.lgdb_name)
    if len(paths) != total:
        raise BackfillError(
            "LGDB keys 数量({0}) 与 len({1}) 不一致: {2}".format(
                len(paths), total, spec.lgdb_name
            )
        )
    return paths


def max_anchor_from_keys(client: LgdbClient, spec: LgdbTable) -> Optional[str]:
    """从 key 路径回读 max(anchor)，避免凭记忆或源数据反推。"""
    if spec.lgdb_name in NO_DATE_KEY:
        return None

    prefix = spec.lgdb_name + ":"
    anchors: List[str] = []
    for path in lgdb_keys(client, spec.lgdb_name):
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        suffix = path[len(prefix):]
        if spec.lgdb_name == "同花顺大单":
            # key2 = ts:amount:direction
            parts = suffix.split(":", 1)
            if len(parts) == 2:
                anchors.append(parts[1].split(":", 1)[0])
        elif spec.duckdb_table == "etf_nav":
            # key = code:date
            parts = suffix.split(":", 1)
            if len(parts) == 2:
                anchors.append(parts[1])
        else:
            # 其余表的第一层 key 是 date
            anchors.append(suffix.split(":", 1)[0])

    if not anchors:
        return None
    return max(anchors)


def write_batch(
    client: LgdbClient,
    entries: List[Dict[str, Any]],
    max_retries: int,
) -> None:
    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        try:
            result = client.mset(entries)
            if not isinstance(result, list) or len(result) != len(entries):
                raise BackfillError(
                    "mset 返回条数异常: {0} != {1}".format(
                        result, len(entries)
                    )
                )
            return
        except (LgdbError, BackfillError) as exc:
            last_error = exc
            if attempt >= max_retries:
                raise
            logger.warning(
                "mset 批写入失败，第 %d 次重试: %s",
                attempt + 1,
                exc,
            )
            time.sleep(2 * (attempt + 1))
    if last_error:
        raise last_error


def print_progress(
    spec: LgdbTable,
    done: int,
    total: int,
    skipped: int,
) -> None:
    if total <= 0:
        return
    progress_every = 1
    if total > 100:
        progress_every = max(1, total // 10)
    if done == total or done % progress_every == 0:
        print(
            "[{0}] 迁移 {1}/{2} ({3:.1f}%) | 跳过 {4}".format(
                spec.lgdb_name, done, total, done * 100.0 / total, skipped
            ),
            flush=True,
        )


def verify_table(
    client: LgdbClient,
    spec: LgdbTable,
    sql_timeout: float,
) -> bool:
    source = source_stats(spec.duckdb_table, sql_timeout)
    lg_count = lgdb_len(client, spec.lgdb_name)
    lg_anchor = max_anchor_from_keys(client, spec)
    issues: List[str] = []

    if lg_count != source["count"]:
        issues.append(
            "count 不一致: LGDB={0} DuckDB={1}".format(
                lg_count, source["count"]
            )
        )

    if spec.lgdb_name not in NO_DATE_KEY and source["max"] is not None:
        if lg_anchor is None or str(lg_anchor) != str(source["max"]):
            issues.append(
                "max({0}) 不一致: LGDB={1} DuckDB={2}".format(
                    source["anchor_col"], lg_anchor, source["max"]
                )
            )

    if issues:
        logger.error("回读核对失败 %s: %s", spec.lgdb_name, "; ".join(issues))
        for issue in issues:
            print("[FAIL] {0}: {1}".format(spec.lgdb_name, issue), flush=True)
        return False

    anchor_text = str(lg_anchor) if lg_anchor is not None else "无 date key"
    print(
        "[OK] {0}: LGDB count={1}, DuckDB count={2}, max({3})={4}".format(
            spec.lgdb_name,
            lg_count,
            source["count"],
            source["anchor_col"],
            anchor_text,
        ),
        flush=True,
    )
    logger.info(
        "回读核对通过 %s: count=%s max(%s)=%s",
        spec.lgdb_name,
        lg_count,
        source["anchor_col"],
        anchor_text,
    )
    return True


def migrate_table(
    client: LgdbClient,
    spec: LgdbTable,
    args: argparse.Namespace,
) -> bool:
    source_before = source_stats(spec.duckdb_table, args.sql_timeout)
    lg_before = lgdb_len(client, spec.lgdb_name)

    if args.dry_run:
        pending_estimate = max(0, source_before["count"] - lg_before)
        print(
            "[DRY-RUN] {0} <- {1} | source={2} count={3} max({4})={5} "
            "min={6} lgdb_len={7} pending~={8} batch={9}".format(
                spec.lgdb_name,
                spec.duckdb_table,
                STOCKDB_SOURCE,
                source_before["count"],
                source_before["anchor_col"],
                source_before["max"],
                source_before["min"],
                lg_before,
                pending_estimate,
                args.batch_size,
            ),
            flush=True,
        )
        return True

    logger.info(
        "开始迁移 %s(%s): source count=%s max(%s)=%s lgdb_len=%s",
        spec.lgdb_name,
        spec.duckdb_table,
        source_before["count"],
        source_before["anchor_col"],
        source_before["max"],
        lg_before,
    )

    existing = existing_key_set(client, spec)
    max_rows = max(args.max_rows, source_before["count"] + 1000)
    columns, rows = fetch_source_rows(spec, max_rows, args.sql_timeout)

    if len(rows) != source_before["count"]:
        source_after = source_stats(spec.duckdb_table, args.sql_timeout)
        if len(rows) != source_after["count"]:
            raise BackfillError(
                "源表行数与统计不一致: 读取={0} 前统计={1} 后统计={2} "
                "({3})".format(
                    len(rows),
                    source_before["count"],
                    source_after["count"],
                    spec.duckdb_table,
                )
            )
        source_before = source_after

    entries: List[Dict[str, Any]] = []
    for seq, row in enumerate(rows, 1):
        value = row_to_value(spec, row, columns, seq)
        entries.append(build_entry(spec, value))

    pending = [entry for entry in entries if entry["_key_path"] not in existing]
    skipped = len(entries) - len(pending)
    total = len(entries)

    if not pending:
        print(
            "[{0}] 无需写入：已存在 {1}/{2}".format(
                spec.lgdb_name, skipped, total
            ),
            flush=True,
        )
        return verify_table(client, spec, args.sql_timeout)

    written = 0
    for start in range(0, len(pending), args.batch_size):
        batch = pending[start:start + args.batch_size]
        write_batch(client, batch, args.max_retries)
        written += len(batch)
        print_progress(spec, written, len(pending), skipped)

    logger.info(
        "迁移完成 %s: 写入=%s 跳过=%s 总源行=%s",
        spec.lgdb_name,
        written,
        skipped,
        total,
    )
    print(
        "[{0}] 写入完成：本次 {1}，跳过 {2}，源行 {3}".format(
            spec.lgdb_name, written, skipped, total
        ),
        flush=True,
    )
    return verify_table(client, spec, args.sql_timeout)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="DuckDB(10.10.10.10:8000) 自定义表全量回填 LGDB"
    )
    table_choices = []
    for spec in CUSTOM_TABLES:
        table_choices.append(spec.duckdb_table)
        table_choices.append(spec.lgdb_name)
    parser.add_argument(
        "--table",
        choices=table_choices,
        help="只迁移单表（DuckDB 表名或 LGDB 表名）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="每批 mset 条数（默认 500）",
    )
    parser.add_argument(
        "--ssh-timeout",
        type=float,
        default=120.0,
        help="单次远端 mset SSH 超时秒数（默认 120）",
    )
    parser.add_argument(
        "--http-timeout",
        type=float,
        default=120.0,
        help="LGDB HTTP 读超时秒数（默认 120）",
    )
    parser.add_argument(
        "--sql-timeout",
        type=float,
        default=300.0,
        help="DuckDB /api/sql 请求超时秒数（默认 300）",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=1_000_000,
        help="单次源表 SELECT 最大行数（默认 1000000）",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="mset 批写入失败重试次数（默认 3）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印迁移计划，不写入 LGDB",
    )
    args = parser.parse_args(argv)
    if args.batch_size <= 0:
        parser.error("--batch-size 必须大于 0")
    if args.max_rows <= 0:
        parser.error("--max-rows 必须大于 0")
    if args.max_retries < 0:
        parser.error("--max-retries 不能为负")
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="backfill-lgdb.log")

    with LgdbClient(
        http_timeout=(10.0, args.http_timeout),
        ssh_timeout=args.ssh_timeout,
    ) as client:
        specs = _select_specs(args.table)
        failures: List[str] = []
        for spec in specs:
            try:
                ok = migrate_table(client, spec, args)
                if not ok:
                    failures.append(spec.duckdb_table)
            except Exception as exc:
                logger.exception("迁移失败 %s", spec.lgdb_name)
                print(
                    "[ERROR] {0}: {1}".format(spec.lgdb_name, exc),
                    flush=True,
                )
                failures.append(spec.duckdb_table)

    if args.dry_run:
        if failures:
            print(
                "DRY-RUN RESULT: FAIL ({0})".format(", ".join(failures)),
                flush=True,
            )
            return 1
        print("DRY-RUN RESULT: PASS，未写入任何 LGDB 数据", flush=True)
    elif failures:
        print(
            "BACKFILL RESULT: FAIL ({0})".format(", ".join(failures)),
            flush=True,
        )
        return 1
    else:
        print("BACKFILL RESULT: PASS", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
