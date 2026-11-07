#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""stockdb 每表水位 + 原子发布（NAS 侧，无第三方依赖）。

背景（D11–D13）
---------------
`.15` 的 `manifest.txt` 是**文件级**清单（sha256/size/path），没有表语义；
`sync_ready.json` 也只有整清单指纹。因此“某张表更新到哪一天、多少行”只能
在同步完成后查读服务（`stockdb.service:7899`）自算。

本脚本做三件事：

1. 逐表取水位：`rows`（cmd=len）、`max_date`（键探针）、`sha256`（水位摘要）。
2. 生成 `snapshot_id`，把整份水位写到 `snapshot/staging/<id>.json`。
3. 校验通过后 **原子替换** `snapshot/current.json`；失败只写 `stale.json`，
   旧 `current.json` 原样保留（失败不切换）。

口径说明（必须随结果一起读）
--------------------------
- `rows` 是 `cmd=len` 的真实计数。分钟表全量计数很慢（实测 >180s），
  默认给 1800s；超时则写 `rows=null` + `rows_status="timeout"`，不伪造数字。
- `max_date` 对超大表（日k/分钟k/mult）用固定样本标的最近交易日探针，
  是**下界**而非全表精确最大值；字段 `max_date_scope="sample"` 明示。
  小表直接 `cmd=keys` 取全量键，`max_date_scope="full"`。
- `sha256` 是**水位摘要**（表名/行数/首末键/最大日期的规范化 JSON 的 sha256），
  不是全表内容哈希；字段 `sha256_scope="watermark"` 明示。

用法
----
    python3 table_watermark.py --print
    python3 table_watermark.py --publish --source-manifest-sha <sha>
    python3 table_watermark.py --rollback <snapshot_id>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DEFAULT_BASE = Path("/vol1/1000/appdata/stockdb/snapshot")
DEFAULT_URL = "http://127.0.0.1:7899"
CST = timezone(timedelta(hours=8))

# 每张表的键形态。probe_symbols 只用于超大表的 max_date 下界探针。
TABLES: dict[str, dict] = {
    "日k": {"kind": "symbol_date", "core": True, "probe": ("000001", "600519", "300750", "510300")},
    "分钟k": {
        "kind": "symbol_datetime",
        "core": True,
        "probe": ("000001", "600519", "300750", "510300"),
        # 全表 len 实测 >180s；超时不伪造行数，允许发布但明确标记。
        "rows_optional": True,
    },
    "mult": {"kind": "symbol_date", "core": False, "probe": ("000001", "600519")},
    "每日板块": {"kind": "date_first", "core": True},
    "每日概念": {"kind": "date_first", "core": True},
    "每日大盘": {"kind": "date_first", "core": True},
    "每日情绪": {"kind": "date_only", "core": True},
    "每日龙虎榜": {"kind": "date_first", "core": True},
    "每日两融": {"kind": "date_only", "core": True},
    "基金净值": {"kind": "symbol_date", "core": True, "full_keys": True},
    "每日板块情绪": {"kind": "date_first", "core": False},
    "同花顺行业资金流": {"kind": "date_first", "core": False},
    "同花顺竞价异动": {"kind": "date_first", "core": False},
    "同花顺大单": {"kind": "symbol_datetime", "core": False},
    "同花顺自选": {"kind": "other", "core": False},
    "资金流水": {"kind": "date_first", "core": False},
}

DATE_RE = re.compile(r"(20\d{2})-?(\d{2})-?(\d{2})")


def _now() -> str:
    return datetime.now(CST).isoformat(timespec="seconds")


def _http_json(url: str, params: dict, timeout: float) -> object:
    query = urllib.parse.urlencode(params)
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}{query}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    if not body:
        raise ValueError("empty body")
    return json.loads(body)


def _table_len(url: str, table: str, timeout: float) -> tuple[int | None, str]:
    try:
        value = _http_json(url, {"cmd": "len", "t": table, "json": 1}, timeout)
    except Exception as exc:  # noqa: BLE001
        return None, f"timeout/error: {exc}"
    try:
        return int(value), "ok"
    except (TypeError, ValueError):
        return None, f"unexpected: {value!r}"


def _keys(url: str, key_prefix: str, timeout: float) -> list[str]:
    value = _http_json(url, {"cmd": "keys", "t": key_prefix, "json": 1}, timeout)
    if not isinstance(value, list):
        raise ValueError(f"keys 返回非数组: {type(value).__name__}")
    return [str(item) for item in value]


def _date_from_key(key: str) -> str | None:
    """从键里抽日期（支持 20261106 / 2026-11-06 / 20261106150000）。

    只取**第一个**合法日期 token：`资金流水:<date>:<seq>` 的 seq 里也可能
    嵌着 `20xx` 片段，取全键最大值会造出 2080 年这种假日期。
    """
    for match in DATE_RE.finditer(key):
        year, month, day = match.groups()
        try:
            return date(int(year), int(month), int(day)).isoformat()
        except ValueError:
            continue
    return None


def _recent_trading_days(limit: int = 12) -> list[str]:
    """最近 N 个工作日（YYYYMMDD），只用于探针；不读交易日历。"""
    days: list[str] = []
    cursor = datetime.now(CST).date()
    while len(days) < limit:
        if cursor.weekday() < 5:
            days.append(cursor.strftime("%Y%m%d"))
        cursor -= timedelta(days=1)
    return days


def _probe_max_date(url: str, table: str, spec: dict, timeout: float) -> str | None:
    """超大表 max_date 下界：固定样本标的 × 最近工作日，任一命中取最大。"""
    best: str | None = None
    for symbol in spec.get("probe", ()):
        for ymd in _recent_trading_days():
            key = f"{table}:{symbol}:{ymd}" if spec["kind"] == "symbol_date" else f"{table}:{symbol}:{ymd}150000"
            try:
                value = _http_json(url, {"cmd": "get", "t": key, "json": 1}, timeout)
            except Exception:  # noqa: BLE001 — 探针失败不改变水位，只是少一个下界
                continue
            if value:
                iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
                if best is None or iso > best:
                    best = iso
                break
    return best


def table_watermark(url: str, table: str, spec: dict, *, len_timeout: float, key_timeout: float) -> dict:
    rows, rows_status = _table_len(url, table, len_timeout)
    first_key = last_key = None
    max_date = None
    scope = "sample"
    try:
        if spec.get("full_keys"):
            keys = _keys(url, table, key_timeout)
            if keys:
                first_key, last_key = keys[0], keys[-1]
                max_date = max((d for d in (_date_from_key(k) for k in keys) if d), default=None)
                scope = "full"
        elif spec["kind"] in ("symbol_date", "symbol_datetime"):
            # 用第一只样本标的的键序列给 first/last；max_date 仍走工作日探针。
            symbol = spec.get("probe", ("000001",))[0]
            keys = _keys(url, f"{table}:{symbol}", key_timeout)
            if keys:
                first_key, last_key = keys[0], keys[-1]
            max_date = _probe_max_date(url, table, spec, timeout=min(key_timeout, 10.0))
        elif spec["kind"] in ("date_first", "date_only"):
            keys = _keys(url, table, key_timeout)
            if keys:
                first_key, last_key = keys[0], keys[-1]
                max_date = max((d for d in (_date_from_key(k) for k in keys) if d), default=None)
                scope = "full"
        else:
            keys = _keys(url, table, key_timeout)
            if keys:
                first_key, last_key = keys[0], keys[-1]
                max_date = max((d for d in (_date_from_key(k) for k in keys) if d), default=None)
                scope = "full"
    except Exception as exc:  # noqa: BLE001 — 键探针失败不影响 rows
        scope = f"error: {exc}"

    digest_payload = {
        "table": table,
        "rows": rows,
        "max_date": max_date,
        "first_key": first_key,
        "last_key": last_key,
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    return {
        "table": table,
        "rows": rows,
        "rows_status": rows_status,
        "max_date": max_date,
        "max_date_scope": scope,
        "first_key": first_key,
        "last_key": last_key,
        "sha256": digest,
        "sha256_scope": "watermark",
        "published_at": _now(),
    }


def collect(url: str, *, len_timeout: float, key_timeout: float) -> dict:
    started = time.time()
    tables = {
        name: table_watermark(url, name, spec, len_timeout=len_timeout, key_timeout=key_timeout)
        for name, spec in TABLES.items()
    }
    payload = {
        "snapshot_id": None,
        "source": "stockdb",
        "endpoint": url,
        "generated_at": _now(),
        "elapsed_s": round(time.time() - started, 2),
        "tables": tables,
    }
    digest = hashlib.sha256(
        json.dumps(
            {name: item["sha256"] for name, item in sorted(tables.items())},
            ensure_ascii=False,
            sort_keys=True,
        ).encode()
    ).hexdigest()
    payload["snapshot_id"] = digest
    return payload


def validate(payload: dict) -> list[str]:
    errors: list[str] = []
    tables = payload.get("tables", {})
    for name, spec in TABLES.items():
        item = tables.get(name)
        if item is None:
            errors.append(f"{name}: 缺少水位")
            continue
        if spec.get("core"):
            rows = item.get("rows")
            if rows is None:
                if not spec.get("rows_optional"):
                    errors.append(f"{name}: rows 不可用 ({item.get('rows_status')})")
            elif rows <= 0:
                errors.append(f"{name}: rows={rows} 为空")
            if not item.get("max_date"):
                errors.append(f"{name}: max_date 为空")
    return errors


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def publish(payload: dict, base: Path, *, source_manifest_sha: str | None, force: bool = False) -> int:
    base.mkdir(parents=True, exist_ok=True)
    snapshot_id = payload["snapshot_id"]
    payload["source_manifest_sha256"] = source_manifest_sha
    staging = base / "staging" / f"{snapshot_id}.json"
    _atomic_json(staging, payload)
    errors = validate(payload)
    if errors and not force:
        _atomic_json(
            base / "stale.json",
            {
                "stale": True,
                "failed_at": _now(),
                "reason": "watermark validation failed",
                "errors": errors,
                "candidate_snapshot_id": snapshot_id,
                "last_good_snapshot_id": _read_json(base / "current.json").get("snapshot_id")
                if (base / "current.json").exists()
                else None,
            },
        )
        print("[FAIL] 水位校验失败，current.json 保持不变：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 2

    history = base / "history"
    history.mkdir(parents=True, exist_ok=True)
    _atomic_json(history / f"{snapshot_id}.json", payload)
    os.replace(staging, base / "current.json")
    stale = base / "stale.json"
    if stale.exists():
        stale.unlink()
    print(f"[ok] published snapshot {snapshot_id[:12]} -> {base / 'current.json'}")
    return 0


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def rollback(base: Path, snapshot_id: str) -> int:
    source = base / "history" / f"{snapshot_id}.json"
    if not source.exists():
        print(f"[FAIL] 找不到历史快照 {snapshot_id}", file=sys.stderr)
        return 2
    payload = _read_json(source)
    os.replace(source, base / "current.json")
    _atomic_json(
        base / "rollback.json",
        {"rolled_back_at": _now(), "snapshot_id": snapshot_id},
    )
    print(f"[ok] rolled back current.json -> {snapshot_id[:12]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="stockdb 每表水位与原子发布")
    parser.add_argument("--url", default=os.environ.get("STOCKDB_URL", DEFAULT_URL))
    parser.add_argument("--base", default=os.environ.get("STOCKDB_SNAPSHOT_DIR", str(DEFAULT_BASE)))
    parser.add_argument("--len-timeout", type=float, default=1800.0)
    parser.add_argument("--key-timeout", type=float, default=120.0)
    parser.add_argument("--publish", action="store_true", help="采集并原子发布 current.json")
    parser.add_argument("--print", action="store_true", help="只打印水位 JSON")
    parser.add_argument("--force", action="store_true", help="校验失败也发布（仅人工修复用）")
    parser.add_argument("--source-manifest-sha", default=None)
    parser.add_argument("--rollback", default=None, metavar="SNAPSHOT_ID")
    args = parser.parse_args(argv)

    base = Path(args.base)
    if args.rollback:
        return rollback(base, args.rollback)

    payload = collect(args.url, len_timeout=args.len_timeout, key_timeout=args.key_timeout)
    if args.print or not args.publish:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    if args.publish:
        return publish(payload, base, source_manifest_sha=args.source_manifest_sha, force=args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main())
