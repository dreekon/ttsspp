"""Parquet schema 漂移审计（只读）。

`schema_registry` 是**新写入**的契约；历史分区允许漂移。本模块把漂移变成
可查询的结构化结果，供运维脚本和将来的 `/api/data/status` 复用，不修改任何
parquet 文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from app.services.schema_registry import TABLES, TableSchema, get_schema
from app.services.table_reader import partition_files


@dataclass
class SchemaVariant:
    signature: tuple[str, ...]
    files: list[str] = field(default_factory=list)
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()
    order_ok: bool = True
    type_mismatches: tuple[tuple[str, str, str], ...] = ()

    @property
    def conforming(self) -> bool:
        return not self.missing and not self.extra and self.order_ok and not self.type_mismatches

    def as_dict(self) -> dict:
        return {
            "signature": list(self.signature),
            "count": len(self.files),
            "examples": self.files[:3],
            "missing": list(self.missing),
            "extra": list(self.extra),
            "order_ok": self.order_ok,
            "type_mismatches": [
                {"column": col, "expected": expected, "actual": actual}
                for col, expected, actual in self.type_mismatches
            ],
            "conforming": self.conforming,
        }


@dataclass
class TableAudit:
    table: str
    schema: TableSchema
    files: int
    recent_files: int
    variants: list[SchemaVariant]
    recent: list[SchemaVariant]
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def recent_drift(self) -> list[SchemaVariant]:
        return [v for v in self.recent if not v.conforming]

    def as_dict(self) -> dict:
        return {
            "table": self.table,
            "files": self.files,
            "contract": list(self.schema.names),
            "partitioning": self.schema.partitioning,
            "variants": [v.as_dict() for v in self.variants],
            "recent": {
                "checked": self.recent_files,
                "conforming": sum(len(v.files) for v in self.recent if v.conforming),
                "drift": [v.as_dict() for v in self.recent_drift],
            },
            "errors": [{"path": path, "error": error} for path, error in self.errors],
            "ok": not self.recent_drift and not self.errors,
        }


def _table_files(data_dir: Path, table: str) -> list[Path]:
    base = Path(data_dir) / table
    if not base.is_dir():
        return []
    # 不能写 `base.glob("date=*/part.parquet")`：上游首次写分区落
    # `part-stream-{i}.parquet`，只认 `part.parquet` 会让「刚同步的那一天」整分区
    # 从审计里消失 —— 而审计的用途恰恰是发现最新 schema 漂移，漏掉最新一天最致命。
    # 摊平全部文件（一个分区可能有多个分片），不只看第一个。
    partitioned = [
        p for _, files in partition_files(table, data_dir=data_dir) for p in files
    ]
    if partitioned:
        return partitioned
    # 单文件表（financials / fund_nav 等）没有 `date=` 分区，partition_files 返回空，
    # 自然落到这里按单文件探测。
    return sorted({*base.glob("*.parquet"), *base.glob("part.parquet")})


def _variant_for(
    schema: TableSchema,
    names: tuple[str, ...],
    dtypes: dict[str, pl.DataType],
) -> SchemaVariant:
    expected = schema.names
    expected_set = set(expected)
    actual_set = set(names)
    allowed_extra = set(schema.allowed_extra)
    extra = tuple(name for name in names if name not in expected_set and name not in allowed_extra)
    mismatches = tuple(
        (name, str(dtype), str(dtypes[name]))
        for name, dtype in schema.columns
        # Null 是「全空列」的类型占位，读侧 cast 后与任意契约类型兼容；
        # 把它当漂移会让 instruments.limit_up/down 这类合法空列永久报红。
        if name in dtypes and dtypes[name] != dtype and dtypes[name] != pl.Null
    )
    return SchemaVariant(
        signature=tuple(f"{name}:{dtypes[name]}" for name in names),
        missing=tuple(name for name in expected if name not in actual_set),
        extra=extra,
        order_ok=names[: len(expected)] == expected,
        type_mismatches=mismatches,
    )


def audit_table(
    data_dir: Path,
    table: str,
    *,
    last: int = 20,
    scan_all: bool = True,
) -> TableAudit:
    """扫描单表 schema；只读 parquet 元数据，不读取数据页。

    `scan_all=False` 时只扫最近 `last` 个文件，适合 API 健康快照；默认全量扫描，
    适合离线审计脚本统计历史变体。
    """
    schema = get_schema(table)
    all_paths = _table_files(data_dir, table)
    paths = all_paths if scan_all else all_paths[-max(last, 1) :]
    grouped: dict[tuple[str, ...], SchemaVariant] = {}
    order: list[tuple[str, ...]] = []
    errors: list[tuple[str, str]] = []
    recent_paths = paths[-max(last, 1) :] if paths else []
    recent_signatures: list[tuple[str, ...]] = []

    for path in paths:
        try:
            parsed = pl.read_parquet_schema(path)
        except Exception as exc:  # noqa: BLE001 — 审计必须继续扫描其余分区
            errors.append((str(path), str(exc)))
            continue
        names = tuple(parsed)
        signature = tuple(f"{name}:{parsed[name]}" for name in names)
        variant = grouped.get(signature)
        if variant is None:
            variant = _variant_for(schema, names, parsed)
            grouped[signature] = variant
            order.append(signature)
        variant.files.append(str(path))
        if path in recent_paths and signature not in recent_signatures:
            recent_signatures.append(signature)

    variants = [grouped[sig] for sig in order]
    recent_set = {str(path) for path in recent_paths}
    recent = [
        SchemaVariant(
            signature=grouped[sig].signature,
            files=[path for path in grouped[sig].files if path in recent_set],
            missing=grouped[sig].missing,
            extra=grouped[sig].extra,
            order_ok=grouped[sig].order_ok,
            type_mismatches=grouped[sig].type_mismatches,
        )
        for sig in recent_signatures
        if sig in grouped
    ]
    return TableAudit(
        table=table,
        schema=schema,
        files=len(paths),
        recent_files=len(recent_paths),
        variants=variants,
        recent=recent,
        errors=errors,
    )


def audit_tables(
    data_dir: Path,
    tables: list[str] | tuple[str, ...] | None = None,
    *,
    last: int = 20,
    scan_all: bool = True,
) -> dict:
    selected = list(tables or TABLES)
    audits = [audit_table(data_dir, table, last=last, scan_all=scan_all) for table in selected]
    return {
        "data_dir": str(Path(data_dir)),
        "tables": {audit.table: audit.as_dict() for audit in audits},
        "summary": {
            "tables": len(audits),
            "files": sum(audit.files for audit in audits),
            "drifted": [audit.table for audit in audits if audit.recent_drift],
            "errors": sum(len(audit.errors) for audit in audits),
        },
    }


def format_report(report: dict) -> str:
    lines = [
        f"data_dir: {report['data_dir']}",
        (
            f"tables={report['summary']['tables']} "
            f"files={report['summary']['files']} "
            f"drifted={len(report['summary']['drifted'])} "
            f"errors={report['summary']['errors']}"
        ),
    ]
    for table, item in report["tables"].items():
        lines.append("")
        lines.append(
            f"[{table}] files={item['files']} variants={len(item['variants'])} "
            f"recent={item['recent']['checked']} "
            f"recent_ok={item['recent']['conforming']}"
        )
        if item["errors"]:
            lines.append(f"  errors: {len(item['errors'])}")
        for variant in item["variants"]:
            reason = []
            if variant["missing"]:
                reason.append(f"missing={variant['missing']}")
            if variant["extra"]:
                reason.append(f"extra={variant['extra']}")
            if not variant["order_ok"]:
                reason.append("order=drift")
            if variant["type_mismatches"]:
                reason.append(f"types={len(variant['type_mismatches'])}")
            suffix = " ok" if not reason else " " + " ".join(reason)
            example = variant["examples"][0] if variant["examples"] else ""
            lines.append(f"  {variant['count']:5d}x{suffix}  {example}")
    return "\n".join(lines)
