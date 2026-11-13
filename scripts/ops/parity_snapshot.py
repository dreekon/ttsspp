#!/usr/bin/env python3
"""数据仓库对拍快照：改动前后「同一条命令」比对数据落盘结果（只读）。

## 为什么需要它

数据修复/迁移过去只能「跑完看着差不多」：没有基线，就没有验收。分时口径那次
（5,443 只标的除权日前涨跌幅偏，最大 249 倍）拖了两个月才被发现，直接原因是
没有任何工具能回答「这次改动到底动了哪些分区、是规模变了还是值被改写了」。

本工具只做三件事：

1. `snapshot`：给定 data_dir 和表名，输出每分区的 {文件数, 行数, sha256}；
2. `diff`：比对两份快照，把差异分成 **分区增删 / 行数变化 / 内容变化** 三类
   —— 第三类「行数没变但字节变了」最危险，是值被改写但规模不变的信号；
3. `verify`：数据迁移后，用预期的 (symbol,date) 清单验收，确认实际变化的
   分区不多不少。

## 只读约定

`snapshot` 只读 data_dir，只写 `--out` 指定的路径；不 mkdir、不 touch、不修复。

## 为什么走 table_reader

分区内数据文件不一定是 `part.parquet`：上游 `kline_sync` 首次写入落
`part-stream-{i}.parquet`，第二次追加才合并回 `part.parquet`，绝大多数交易日
永久停留在 stream 命名。只认 `part.parquet` 会把它们当成空分区。因此枚举统一
走 `app.services.table_reader.partition_parquets()`（内部即
`repository.partition_parquets`，glob `part*.parquet`）。

## 内存

逐分区流式处理：一次只打开一个分区的文件，算完行数和 sha256 立即释放，绝不
`pl.read_parquet(全表)`。行数取 parquet footer 元数据，不加载列数据
（kline_minute 单日约 133 万行，全表 449 分区）。

## verify 的口径限制

快照只存分区级 sha256，不存行级摘要（kline_minute 全表 2,283,525 行，行级
摘要会让 JSON 膨胀到百 MB 级）。因此 verify 校验的是「预期键所在的日期分区
是否恰好是实际变化的分区」：`missing` 是预期键的日期没有变化，`unexpected`
是发生了变化却没有预期键的日期。它**不能**证明某个变化分区内只有预期的那几个
(symbol,date) 被改 —— 那需要改动前的内容，本工具不保留。

用法:
    backend/.venv/bin/python scripts/ops/parity_snapshot.py snapshot \\
        --data-dir data --table kline_minute --out /tmp/snap_a.json
    backend/.venv/bin/python scripts/ops/parity_snapshot.py diff \\
        --before /tmp/snap_a.json --after /tmp/snap_b.json
    backend/.venv/bin/python scripts/ops/parity_snapshot.py verify \\
        --data-dir data --before /tmp/snap_a.json --expect-keys expected.csv
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.services.table_reader import TABLES, partition_parquets  # noqa: E402

SCHEMA_VERSION = 1

# 单文件表（partitioning == "single"）的落盘名，与 table_reader 的探测顺序一致。
_SINGLE_FILE_NAMES = ("part.parquet", "all.parquet")

# 单文件表在 per_partition 里的键：没有日期分区，但 diff 需要统一结构。
SINGLE_KEY = "__single__"

_CHUNK = 1 << 20


# ----------------------------------------------------------------------
# 快照
# ----------------------------------------------------------------------


def _single_file(table_dir: Path, table: str) -> Path | None:
    for name in _SINGLE_FILE_NAMES:
        candidate = table_dir / name
        if candidate.is_file():
            return candidate
    candidate = table_dir / f"{table}.parquet"
    return candidate if candidate.is_file() else None


def _file_rows(path: Path) -> int:
    """parquet footer 里的行数；不读列数据。损坏文件直接报错，不静默当 0。"""
    try:
        return pq.ParquetFile(path).metadata.num_rows
    except Exception as e:
        raise RuntimeError(f"读取 parquet 元数据失败: {path}: {e}") from e


def _partition_record(files: list[Path]) -> dict:
    """单分区摘要：文件名升序拼接后算 sha256，行数为各文件 footer 行数之和。"""
    digest = hashlib.sha256()
    rows = 0
    for path in files:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                digest.update(chunk)
        rows += _file_rows(path)
    return {"files": len(files), "rows": rows, "sha256": digest.hexdigest()}


def snapshot_table(data_dir: Path, table: str) -> dict:
    """单表快照。date 分区表逐分区流式处理；single 表按一个虚拟分区记录。"""
    base = data_dir / table
    if not base.is_dir():
        raise FileNotFoundError(f"数据目录不存在: {base}")

    spec = TABLES.get(table)
    partitioning = spec.partitioning if spec is not None else None

    if partitioning == "single":
        path = _single_file(base, table)
        if path is None:
            return {"partitions": 0, "files": 0, "rows": 0, "per_partition": {}}
        record = _partition_record([path])
        return {
            "partitions": 1,
            "files": record["files"],
            "rows": record["rows"],
            "per_partition": {SINGLE_KEY: record},
        }

    per_partition: dict[str, dict] = {}
    for day_dir in sorted(base.glob("date=*"), key=lambda p: p.name):
        files = partition_parquets(day_dir)
        if not files:  # 空壳目录（建了 date= 但没落文件）不算一天
            continue
        per_partition[day_dir.name[len("date="):]] = _partition_record(files)

    # 未登记表没有 partitioning 声明：没有任何 date= 分区时退回单文件探测，
    # 避免把 `depth5` 这类未登记表误报成空表。
    if partitioning is None and not per_partition:
        path = _single_file(base, table)
        if path is not None:
            record = _partition_record([path])
            return {
                "partitions": 1,
                "files": record["files"],
                "rows": record["rows"],
                "per_partition": {SINGLE_KEY: record},
            }

    return {
        "partitions": len(per_partition),
        "files": sum(r["files"] for r in per_partition.values()),
        "rows": sum(r["rows"] for r in per_partition.values()),
        "per_partition": per_partition,
    }


def build_snapshot(data_dir: Path, tables: list[str]) -> dict:
    # 不写时间戳：快照必须逐字节可复现，否则两次运行无法用 md5 自证一致。
    return {
        "version": SCHEMA_VERSION,
        "data_dir": str(data_dir),
        "tables": {t: snapshot_table(data_dir, t) for t in sorted(set(tables))},
    }


def write_json(path: Path, payload: dict) -> None:
    with path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")


def read_json(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


# ----------------------------------------------------------------------
# 比对
# ----------------------------------------------------------------------


def _diff_partition_maps(before: dict, after: dict) -> dict:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    rows_changed: list[dict] = []
    content_changed: list[dict] = []

    for key in sorted(set(before) & set(after)):
        rb, ra = before[key], after[key]
        if rb["rows"] != ra["rows"]:
            rows_changed.append({"date": key, "before": rb["rows"], "after": ra["rows"]})
        elif rb["sha256"] != ra["sha256"] or rb["files"] != ra["files"]:
            # 行数不变但字节变了：值被改写而规模不变，最危险的一类。
            content_changed.append(
                {"date": key, "files_before": rb["files"], "files_after": ra["files"]}
            )

    return {
        "partitions_added": added,
        "partitions_removed": removed,
        "rows_changed": rows_changed,
        "content_changed": content_changed,
    }


def changed_dates(entry: dict) -> set[str]:
    return (
        set(entry["partitions_added"])
        | set(entry["partitions_removed"])
        | {row["date"] for row in entry["rows_changed"]}
        | {row["date"] for row in entry["content_changed"]}
    )


def _is_empty(entry: dict) -> bool:
    return not any(entry[k] for k in ("partitions_added", "partitions_removed",
                                      "rows_changed", "content_changed"))


def diff_snapshots(before: dict, after: dict) -> dict:
    tables = sorted(set(before.get("tables", {})) | set(after.get("tables", {})))
    per_table: dict[str, dict] = {}
    for table in tables:
        b = before.get("tables", {}).get(table, {}).get("per_partition", {})
        a = after.get("tables", {}).get(table, {}).get("per_partition", {})
        entry = _diff_partition_maps(b, a)
        if not _is_empty(entry):
            per_table[table] = entry
    return {"has_diff": bool(per_table), "tables": per_table}


def format_diff(diff: dict) -> list[str]:
    if not diff["has_diff"]:
        return ["no differences"]
    lines: list[str] = []
    for table, entry in diff["tables"].items():
        lines.append(
            f"{table}: partitions_added={len(entry['partitions_added'])}"
            f" partitions_removed={len(entry['partitions_removed'])}"
            f" rows_changed={len(entry['rows_changed'])}"
            f" content_changed={len(entry['content_changed'])}"
        )
        for day in entry["partitions_added"]:
            lines.append(f"  + {day}")
        for day in entry["partitions_removed"]:
            lines.append(f"  - {day}")
        for row in entry["rows_changed"]:
            lines.append(f"  rows {row['date']}: {row['before']} -> {row['after']}")
        for row in entry["content_changed"]:
            lines.append(
                f"  content {row['date']} (files {row['files_before']}"
                f" -> {row['files_after']})"
            )
    return lines


# ----------------------------------------------------------------------
# 验收
# ----------------------------------------------------------------------


def parse_expect_keys(path: Path) -> list[tuple[str, str]]:
    """CSV，每行 `symbol,date`。表头与空行跳过，其余格式错误直接报错。"""
    keys: list[tuple[str, str]] = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line == "symbol,date":
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) != 2 or not parts[0]:
            raise ValueError(f"{path}:{lineno} 期望 `symbol,date`，实际: {raw!r}")
        try:
            date.fromisoformat(parts[1])
        except ValueError as e:
            raise ValueError(f"{path}:{lineno} 日期不是 YYYY-MM-DD: {raw!r}") from e
        keys.append((parts[0], parts[1]))
    return keys


def resolve_verify_table(before: dict, table: str | None) -> str:
    tables = sorted(before.get("tables", {}))
    if table is not None:
        if table not in tables:
            raise ValueError(f"快照里没有表 {table}；可用: {', '.join(tables) or '(空)'}")
        return table
    if len(tables) == 1:
        return tables[0]
    raise ValueError(
        "快照包含多张表，请用 --table 指定要验收的表；可用: "
        + (", ".join(tables) or "(空)")
    )


def verify(data_dir: Path, before: dict, keys: list[tuple[str, str]], table: str | None) -> dict:
    table_name = resolve_verify_table(before, table)
    before_pp = before.get("tables", {}).get(table_name, {}).get("per_partition", {})
    if set(before_pp) == {SINGLE_KEY}:
        # 单文件表没有日期分区，预期 (symbol,date) 无从落位；静默返回全 missing
        # 会让人误以为「迁移没生效」，这里直接拒绝。
        raise ValueError(
            f"{table_name} 是单文件表（无 date= 分区），verify 只支持按日分区的表"
        )
    after_pp = snapshot_table(data_dir, table_name)["per_partition"]
    entry = _diff_partition_maps(before_pp, after_pp)
    changed = changed_dates(entry)

    expected_dates = {day for _symbol, day in keys}
    missing = [key for key in keys if key[1] not in changed]
    unexpected = sorted(changed - expected_dates)
    return {
        "table": table_name,
        "expected_keys": len(keys),
        "changed_partitions": len(changed),
        "missing": missing,
        "unexpected": unexpected,
    }


def format_verify(result: dict) -> list[str]:
    lines = [
        f"expected {result['expected_keys']} keys,"
        f" actually changed {result['changed_partitions']} partitions,"
        f" missing {len(result['missing'])},"
        f" unexpected {len(result['unexpected'])}"
    ]
    for symbol, day in result["missing"]:
        lines.append(f"  missing: {symbol},{day} (分区未变化)")
    for day in result["unexpected"]:
        lines.append(f"  unexpected: {day} (变化但不在预期清单)")
    return lines


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def _cmd_snapshot(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    snapshot = build_snapshot(data_dir, args.table)
    write_json(Path(args.out), snapshot)
    for table, info in snapshot["tables"].items():
        print(f"{table}: partitions={info['partitions']} files={info['files']}"
              f" rows={info['rows']}")
    print(f"wrote {args.out}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    diff = diff_snapshots(read_json(Path(args.before)), read_json(Path(args.after)))
    for line in format_diff(diff):
        print(line)
    if args.out:
        write_json(Path(args.out), diff)
    return 1 if diff["has_diff"] else 0


def _cmd_verify(args: argparse.Namespace) -> int:
    keys = parse_expect_keys(Path(args.expect_keys))
    result = verify(Path(args.data_dir), read_json(Path(args.before)), keys, args.table)
    for line in format_verify(result):
        print(line)
    return 0 if not result["missing"] and not result["unexpected"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="数据仓库对拍快照（只读）：snapshot / diff / verify",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    snap = sub.add_parser("snapshot", help="输出数据目录的分区摘要快照")
    snap.add_argument("--data-dir", required=True, help="数据根目录（含 <table>/date=*）")
    snap.add_argument("--table", action="append", required=True,
                      help="表名，可重复（表名即目录名）")
    snap.add_argument("--out", required=True, help="快照 JSON 输出路径")
    snap.set_defaults(func=_cmd_snapshot)

    diff = sub.add_parser("diff", help="比对两份快照；有差异退出码 1")
    diff.add_argument("--before", required=True)
    diff.add_argument("--after", required=True)
    diff.add_argument("--out", help="差异 JSON 输出路径（可选）")
    diff.set_defaults(func=_cmd_diff)

    ver = sub.add_parser("verify", help="用预期 (symbol,date) 清单验收迁移结果")
    ver.add_argument("--data-dir", required=True)
    ver.add_argument("--before", required=True)
    ver.add_argument("--expect-keys", required=True, help="CSV，每行 symbol,date")
    ver.add_argument("--table", help="快照含多张表时指定验收哪一张")
    ver.set_defaults(func=_cmd_verify)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
