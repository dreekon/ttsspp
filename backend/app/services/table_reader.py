"""按表名读取 parquet 的统一入口（阶段 2 读路径收敛）。

## 为什么需要它

`backend/app` 下有 150 行 / 52 个文件自己拼 `part.parquet`。这带来两类真实故障：

1. **上游流式落盘命名**：`4d53f66c` 起 `kline_sync` 在分区首次写入时落
   `part-stream-{i}.parquet`，第二次追加才合并回 `part.parquet`。只认后者会把
   最新一天静默当成「无数据」（2026-11-09 实测）。
2. **三代 schema**：`kline_daily_ext` 有 13 / 16 / 17 列三代（2026-10-26 加
   `turnover`+`volume_hand`+`source`，10-29 加 `ref_close`）。跨分区读时若不给
   显式 schema，polars 会**静默只取第一个文件的列**，`select(["turnover"])`
   在 10-26 之前的分区上直接抛 `ColumnNotFoundError`。

本模块把这两件事收成一处：分区枚举统一走 `partition_parquets`，schema 统一
从 `schema_registry` 取并补 `allowed_extra`，缺列补 NULL、多列忽略。

## 分层路由

`data_catalog` 的 `phase_policy` 决定读哪一层：

- `merge_live_gap`（日K/分钟K/指标）：canonical 一旦有该日分区即视为已发布，
  live 只补 canonical 尚未覆盖的日期；
- `canonical_only`（ext 表/复权因子/净值）：只有 canonical；
- `snapshot`：版本化快照，读最新；
- `memory`：实时行情只在内存，本模块直接返回空表。

## 位置选择

放在 `app/services/` 而不是 `app/tickflow/repository.py`：后者是上游文件
（`upgrade-manifest.yaml` 里 `level: L3`），按「不动上游」原则，新增能力优先
放本地独占模块。读点直接 `from app.services.table_reader import read_table`。
"""

from __future__ import annotations

import logging
import os
from datetime import date
from pathlib import Path
from typing import Iterable, Literal

import polars as pl

from app.polars_guard import guarded_collect
from app.services import data_catalog
from app.services.schema_registry import TABLES, get_schema

# `app.tickflow.repository` 在模块顶层 import `app.services.minute_adjust`，而后者
# （以及 minute_gaps / index_sync 等读点）要 import 本模块 —— 顶层 import 会成环。
# 这里延迟到调用时再取；`partition_parquets` 本身不依赖任何导入期的状态。
_PARTITION_PARQUETS = None


def partition_parquets(day_dir: Path) -> list[Path]:
    """单日分区内全部数据文件（兼容 `part-stream-{i}.parquet` 命名）。

    转调 `app.tickflow.repository.partition_parquets` —— 单一实现，避免本模块
    与仓库各自维护一份「哪些文件算数据」的规则。延迟导入见上方说明。
    """
    global _PARTITION_PARQUETS
    if _PARTITION_PARQUETS is None:
        from app.tickflow.repository import partition_parquets as _impl

        _PARTITION_PARQUETS = _impl
    return _PARTITION_PARQUETS(day_dir)

logger = logging.getLogger(__name__)

CollectPriority = Literal["interactive", "background"]

# 单文件表（partitioning == "single"）可能的落盘名；按顺序探测。
_SINGLE_FILE_NAMES = ("part.parquet", "all.parquet")


# ----------------------------------------------------------------------
# 路径与分区枚举
# ----------------------------------------------------------------------


def _table_dir(data_dir: Path | str, table: str) -> Path:
    return Path(data_dir) / table


def _partition_dirs(table_dir: Path, start: date | None, end: date | None) -> list[Path]:
    """[start, end] 区间内有数据文件的分区目录，升序。

    目录名是零填充日期，字典序即时间序；先按目录名裁区间，**再**对区间内的目录
    各做一次 listdir 确认有数据文件（`partition_parquets`），不打开 parquet footer。
    区间裁剪放在 listdir 之前是有意的：全历史读会被裁到几天，省掉 6500 次 listdir。
    """
    if not table_dir.is_dir():
        return []
    out: list[Path] = []
    for entry in sorted(table_dir.glob("date=*"), key=lambda p: p.name):
        raw = entry.name[len("date="):]
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            logger.warning("分区目录名不是日期，跳过: %s", entry)
            continue
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        if partition_parquets(entry):
            out.append(entry)
    return out


def _single_file(table_dir: Path, table: str) -> Path | None:
    """单文件表的落盘文件。优先 registry 约定的名字，再按候选名探测。"""
    for name in _SINGLE_FILE_NAMES:
        candidate = table_dir / name
        if candidate.is_file():
            return candidate
    candidate = table_dir / f"{table}.parquet"
    if candidate.is_file():
        return candidate
    return None


def _date_column(table: str) -> str | None:
    """表的主键里的日期列（`date` / `trade_date`），没有则 None。"""
    # 用 `.get` 而不是 `get_schema`：未登记表（如 `depth5`）不是错误，
    # `read_table` 明确支持它们（按 canonical_only 读、WARN 一次）。
    schema = TABLES.get(table)
    if schema is None:
        return "date"
    for name in schema.primary_key:
        dtype = schema.dtypes.get(name)
        if dtype == pl.Date:
            return name
    return None


# ----------------------------------------------------------------------
# schema
# ----------------------------------------------------------------------


def _registry_schema(tables: Iterable[str]) -> dict[str, pl.DataType]:
    """多张表的列并集（registry 声明 + allowed_extra）。

    同名列以先出现者为准：canonical 在调用方排在 live 前面，所以 canonical 的
    类型优先。这是有意的 —— live 表是 canonical 的子集投影，类型漂移时以已发布
    层为准。

    `allowed_extra` 只有列名没有类型（它是「允许出现」的白名单），这里先占位
    Utf8，实际类型由 `_probe_schema` 覆盖 —— 猜类型会踩 `is_tradable: Boolean`
    这类坑（2026-11-12 实测 `instruments` 直接 SchemaError）。
    """
    merged: dict[str, pl.DataType] = {}
    for table in tables:
        schema = TABLES.get(table)  # 未登记表没有契约列，全靠 `_probe_schema` 兜底
        if schema is None:
            continue
        for name, dtype in schema.columns:
            merged.setdefault(name, dtype)
        for name in schema.allowed_extra:
            merged.setdefault(name, pl.Utf8)
    return merged


def _probe_schema(files: list[str]) -> dict[str, pl.DataType]:
    """从单个文件的 footer 探测实际列，用于补 registry 未声明的列。

    只读一个文件：目的是「用户请求了 registry 里没有、但盘上确实有的列」时不要
    静默返回 NULL。探测失败返回空字典，调用方退回 registry schema。
    """
    if not files:
        return {}
    try:
        return dict(pl.read_parquet_schema(files[0]))
    except Exception as e:  # noqa: BLE001
        logger.debug("parquet schema 探测失败，仅用 registry 声明: %s", e)
        return {}


# ----------------------------------------------------------------------
# 主入口
# ----------------------------------------------------------------------


def read_table(
    table: str,
    start: date | str | None = None,
    end: date | str | None = None,
    *,
    phase: str = "auto",
    columns: list[str] | None = None,
    data_dir: Path | str | None = None,
    priority: CollectPriority = "interactive",
) -> pl.DataFrame:
    """按表名读取 [start, end] 区间的数据。

    Args:
        table: 物理表名（`kline_daily` / `kline_daily_enriched` / `kline_daily_ext` ...）。
            未在 `data_catalog` 登记的表按 canonical_only 处理并打 WARN。
        start / end: 含端点的日期区间；None 表示不设边界。
        phase: `auto`（默认，按 phase_policy 路由）/ `canonical` / `live`。
            研究/回测必须显式传 `canonical`。
        columns: 只读这些列。缺失列以 NULL 补，**不抛错**（跨代 schema 的正常情形）；
            但若请求的列在 registry 与盘上都不存在，抛 `ValueError` —— 静默返回
            全 NULL 列比抛错更难查。
        data_dir: 数据根目录；默认取 `settings.data_dir`。
        priority: polars 并发闸的车道，默认 interactive。

    Returns:
        按 (symbol, 日期列) 升序的 DataFrame；无数据返回空 DataFrame（列名齐全）。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    start_d = _as_date(start)
    end_d = _as_date(end)
    phase_n = data_catalog.normalize_phase(phase)

    spec = data_catalog.dataset_for_table(table)
    if spec is None:
        logger.warning("表 %s 未在 data_catalog 登记，按 canonical_only 读取", table)
        tables = (table,)
        policy = "canonical_only"
    else:
        policy = spec.phase_policy
        if policy == "memory":
            return _empty_for(table, columns)
        if phase_n == "live":
            tables = (spec.live,) if spec.live else ()
        elif phase_n == "canonical":
            tables = (spec.canonical,) if spec.canonical else ()
        else:
            tables = spec.tables
        if not tables:
            return _empty_for(table, columns)

    # auto + merge_live_gap：canonical 已发布该日的分区让位给 live 之外的日期。
    canonical_table = None
    live_table = None
    if policy == "merge_live_gap" and phase_n == "auto":
        canonical_table = spec.canonical
        live_table = spec.live

    frames: list[pl.DataFrame] = []
    canonical_days: set[str] = set()

    ordered = [t for t in tables if t == canonical_table] + [
        t for t in tables if t != canonical_table
    ]
    for name in ordered:
        is_live = name == live_table and name != canonical_table
        day_dirs = _partition_dirs(_table_dir(root, name), start_d, end_d)
        if is_live and canonical_days:
            day_dirs = [d for d in day_dirs if d.name[len("date="):] not in canonical_days]
        frame = _read_dirs(name, day_dirs, root, start_d, end_d, columns, priority)
        if name == canonical_table:
            canonical_days = {d.name[len("date="):] for d in day_dirs}
        if not frame.is_empty():
            frames.append(frame)

    if not frames:
        return _empty_for(table, columns)
    if len(frames) == 1:
        return _finalize(frames[0], table, columns)
    return _finalize(pl.concat(frames, how="diagonal_relaxed"), table, columns)


def _read_dirs(
    table: str,
    day_dirs: list[Path],
    root: Path,
    start: date | None,
    end: date | None,
    columns: list[str] | None,
    priority: CollectPriority,
) -> pl.DataFrame:
    """读一组分区目录；没有 date= 分区时回退到单文件表。"""
    if not day_dirs:
        single = _single_file(_table_dir(root, table), table)
        if single is None:
            return _empty_for(table, columns)
        return _scan_files(table, [str(single)], start, end, columns, priority)

    files: list[str] = []
    for d in day_dirs:
        files.extend(str(p) for p in partition_parquets(d))
    if not files:
        return _empty_for(table, columns)
    return _scan_files(table, files, start, end, columns, priority)


def _scan_files(
    table: str,
    files: list[str],
    start: date | None,
    end: date | None,
    columns: list[str] | None,
    priority: CollectPriority,
) -> pl.DataFrame:
    schema = _registry_schema((table,))
    probed = _probe_schema(files)
    # 探测到的实际类型优先：registry 只声明「契约列」，历史分区的真实类型、
    # 以及 allowed_extra 的类型都只能从盘上得知。
    for name, dtype in probed.items():
        schema[name] = dtype

    requested = list(columns) if columns else None
    if requested:
        unknown = [c for c in requested if c not in schema]
        if unknown:
            raise ValueError(
                f"{table} 不存在列 {unknown}；registry 声明 {sorted(schema)}。"
                "跨代 schema 的缺列请确认列名拼写，本函数不做静默补 NULL。"
            )

    try:
        lf = pl.scan_parquet(
            files,
            schema=schema,
            missing_columns="insert",
            extra_columns="ignore",
            cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
        )
    except pl.exceptions.SchemaError as e:
        # 显式 schema 与某个分区的实际类型不符时 polars 直接抛错。此时退到
        # 「不给 schema」的兼容模式：polars 用第一个文件定类型，后续分区按
        # missing/extra 规则对齐。牺牲「统一类型」换「能读出来」，
        # 并在日志里留痕，避免类型漂移被静默吞掉。
        logger.warning(
            "%s 显式 schema 与分区实际类型不符，退到兼容扫描: %s", table, e,
        )
        lf = pl.scan_parquet(
            files,
            missing_columns="insert",
            extra_columns="ignore",
            cast_options=pl.ScanCastOptions(integer_cast="allow-float"),
        )

    # 日期过滤只在盘上真有这一列时做。历史分区/精简分区可能没有 date 列
    # （2026-11-12 实测：`tests/test_sector_rotation.py` 的 fixture 只写
    # symbol+close），此时靠分区目录枚举已经完成了区间裁剪，不能再按列过滤 ——
    # 否则 `missing_columns="insert"` 补出来的全 NULL 列会把所有行滤掉。
    date_col = _date_column(table)
    if date_col and date_col in schema and date_col in probed:
        if start is not None:
            lf = lf.filter(pl.col(date_col) >= start)
        if end is not None:
            lf = lf.filter(pl.col(date_col) <= end)

    if requested:
        lf = lf.select(requested)

    return guarded_collect(lf, priority=priority)


def _finalize(df: pl.DataFrame, table: str, columns: list[str] | None) -> pl.DataFrame:
    """统一排序，保证调用方拿到稳定顺序。"""
    keys = [c for c in ("symbol", _date_column(table) or "date") if c in df.columns]
    if keys:
        df = df.sort(keys)
    return df


def _empty_for(table: str, columns: list[str] | None) -> pl.DataFrame:
    """空结果也带列名，避免调用方 `.select()` 时才炸。"""
    if columns:
        schema = _registry_schema((table,))
        return pl.DataFrame(
            {c: pl.Series([], dtype=schema.get(c, pl.Utf8)) for c in columns}
        )
    return pl.DataFrame()


def _as_date(value: date | str | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def available_days(
    table: str,
    start: date | str | None = None,
    end: date | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> list[str]:
    """`[start, end]` 区间内**确实落了数据文件**的分区日期（升序 ISO 字符串）。

    与「数 `date=*` 目录」的区别：`part-stream-{i}.parquet` 算有数据（只认
    `part.parquet` 会漏），而「目录建了但一个 part 文件都没有」不算。

    **成本警告**：每个分区都要 listdir 一次。全历史 `kline_daily` 有 6500+ 分区，
    实测约 7 秒 —— 只在离线任务/一次性核对里用。请求路径要「最新一天」请用
    `latest_available_day`，它从最新分区往回短扫，通常一次 listdir 就命中。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    dirs = _partition_dirs(_table_dir(root, table), _as_date(start), _as_date(end))
    return [d.name[len("date="):] for d in dirs]


def has_data(table: str, day: date | str, *, data_dir: Path | str | None = None) -> bool:
    """该分区是否真的落了数据文件（任一 `part*.parquet`）。一次 listdir。"""
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    d = _as_date(day)
    return bool(partition_parquets(_table_dir(root, table) / f"date={d.isoformat()}"))


def partition_day_names(
    table: str, *, data_dir: Path | str | None = None, descending: bool = False
) -> list[str]:
    """该表所有 `date=` 目录名（不验证目录内有没有数据），按需降序。

    只用一次 `os.scandir`：`DirEntry.is_dir()` 在 Linux/macOS 上来自 dirent 本身，
    不额外 stat。写成 `base.glob("date=*")` + `p.is_dir()` 会让每个条目各做一次
    stat —— 6500 分区实测 1.3 秒 vs 31 毫秒，差 40 倍。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    base = _table_dir(root, table)
    if not base.is_dir():
        return []
    out: list[str] = []
    with os.scandir(base) as it:
        for entry in it:
            if not entry.name.startswith("date="):
                continue
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            out.append(entry.name[len("date="):])
    out.sort(reverse=descending)
    return out


def recent_available_days(
    table: str, limit: int, *, data_dir: Path | str | None = None
) -> list[str]:
    """最近 `limit` 个**确实有数据文件**的日分区（升序 ISO 字符串）。

    替代 `sorted(glob("date=*/part.parquet"))[-limit:]`：那个写法既漏
    `part-stream-{i}.parquet` 命名的分区，也会把写到一半的空壳目录当成一天。
    从新往旧逐日 listdir，取满 `limit` 即停，不全量扫。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    out: list[str] = []
    for raw in partition_day_names(table, data_dir=root, descending=True):
        if partition_parquets(_table_dir(root, table) / f"date={raw}"):
            out.append(raw)
            if len(out) >= limit:
                break
    return sorted(out)


def latest_available_day(
    table: str,
    *,
    on_or_before: date | str | None = None,
    max_probe: int = 40,
    data_dir: Path | str | None = None,
) -> str | None:
    """不晚于 `on_or_before` 的最近一个**确实有数据文件**的分区日期。

    目录名枚举（`partition_day_names`，6500 分区约 31ms）拿到候选后，从新往旧
    逐个 listdir 确认，命中即返回。正常情况下第一次就命中；`max_probe` 只兜住
    「尾部有几十个空壳目录」这种异常，超限返回 None 而不是继续全量扫。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    base = _table_dir(root, table)
    limit = _as_date(on_or_before)
    probed = 0
    for raw in partition_day_names(table, data_dir=root, descending=True):
        if limit is not None and raw > limit.isoformat():
            continue
        probed += 1
        if probed > max_probe:
            logger.warning(
                "%s 尾部连续 %d 个分区都没有数据文件，放弃探测（最新候选 %s）",
                table, max_probe, raw,
            )
            return None
        if partition_parquets(base / f"date={raw}"):
            return raw
    return None


def partition_files(
    table: str,
    start: date | str | None = None,
    end: date | str | None = None,
    *,
    data_dir: Path | str | None = None,
) -> list[tuple[str, list[Path]]]:
    """[(ISO 日期, 该分区实际存在的数据文件)]，升序，跳过空壳分区。

    给「要自己逐分区处理」的读点用（按分区算摘要、逐日合并、逐日统计 mtime）：
    它替代的是 `for p in base.glob("date=*/part.parquet")` 这一整类写法 —— 后者
    既漏 `part-stream-{i}.parquet`，又把「目录建了但还没落文件」算成一天。

    与 `read_table` 的分工：要数据本身用 `read_table`（schema 合并、类型兜底都做
    好了）；要「分区 + 文件」这层结构信息才用本函数。
    """
    from app.config import settings

    root = Path(data_dir) if data_dir is not None else Path(settings.data_dir)
    base = _table_dir(root, table)
    start_d = _as_date(start)
    end_d = _as_date(end)
    out: list[tuple[str, list[Path]]] = []
    for raw in partition_day_names(table, data_dir=root):
        if start_d is not None and raw < start_d.isoformat():
            continue
        if end_d is not None and raw > end_d.isoformat():
            continue
        files = partition_parquets(base / f"date={raw}")
        if files:
            out.append((raw, files))
    return out


__all__ = [
    "available_days",
    "has_data",
    "latest_available_day",
    "partition_day_names",
    "partition_files",
    "partition_parquets",
    "read_table",
    "recent_available_days",
]
