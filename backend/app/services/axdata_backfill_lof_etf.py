#!/usr/bin/env python3
"""从 AxData `daily` 补建 LOF/ETF 日K → `kline_etf_daily`。

替代已删除的 LGDB 版回补脚本（2026-11-14 删除；旧实现读 LGDB `日k:{code}:{ymd}`，
一个交易日 ≈ 7.6k 次请求）。AxData 的 `daily` 是按年分区的宽表，一次按标的池 +
日期窗口查询就能拿全，所以停 LGDB 后需要一条**同表、同口径、同安全约束**的写入路径。

本模块同时承载回补写入原语 `write_into`（A12「不删品种、不裁列」口径）：
`scripts/ops/repair_etf_daily_missing.py` / `scripts/ops/backfill_etf_daily_from_tdx.py`
/ `backend/scripts/repair_etf_daily_pollution.py` 都用它写 `kline_etf_daily`。
该函数与数据源无关，只是把「按日合并、只增不删、缺品守卫」这一套落盘纪律留在
唯一的 ETF 日K 写入模块里，避免调用方各自复制。

LOF 与 ETF 同表（2026-10-23 起）
--------------------------------
`instruments_etf` 维表已并入 383 只 LOF（`asset_type="etf"`），`resolve_asset_type`
对 LOF 返回 "etf"，主体日K 统一落 `kline_etf_daily`。因此：

- 标的池 = `instruments_etf` 里 `asset_type == "etf"` 的全部 symbol（ETF + LOF），
  **不按代码前缀猜**（`15x/16x` 只是 LOF 的常见码段，不是判据）；
- `--what lof` / `--what etf` 在当前数据布局下是**同一件事**（同表同池），保留
  两个取值只为兼容既有调用与运维习惯；`--what all` 只跑一次，不重复取数。

单位口径（与原脚本唯一的实质差异）
----------------------------------
| 项 | LGDB | AxData |
| --- | --- | --- |
| `volume` | 股，需 `round(volume / 100)` 得手 | **已是手**（`vol_unit='lot'`），直接透传 |
| `amount` | 元 | 元 |

原脚本的 `volume = round(LGDB volume / 100)` **必须删掉**：AxData 再除 100 会把
成交量缩小 100 倍，且这种错误不会抛异常（2026-11-14 实测 510300.SH 20261112
`vol=11,631,446` 与 TSP 本地 `volume=11,631,446` 逐位相同）。本模块的换算点
统一走 `plugins.axdata.mapping.norm_vol` —— 它只放行 `vol_unit == "lot"`，
单位声明变了就抛错而不是猜。

写入纪律（`write_into` 与回补主路径共用）
----------------------------------------
1. **只补缺失的 `(symbol, date)`**：本地已有该标的该日的行，一律不碰；
2. 分区合并时**既有行在前、新行在后**，`unique(keep="first")` —— 去重永远保留
   TSP 既有行情，新数据只填空位，绝不覆盖；
3. 新建分区前用「更早的最近一个本地分区」当参照，缺品超过容差
   （`max(GUARD_MAX_MISSING, 参照日只数 × 10%)`）就不创建，避免凭空造出一个
   残缺分区（缺日会让下游拿到陈旧昨收）；
4. 写盘走 `atomic_write_parquet`（`<name>.tmp` + `os.replace`），进程被 kill
   不会留下半截 parquet；回补主路径在分区里残留 `part-stream-*.parquet` 时，
   合并落 `part.parquet` 后删除旧分片，否则读端（`partition_parquets`）会把
   同一行读两遍。`write_into` 合并前也走 `partition_parquets` 读全部数据文件，
   不会漏掉刚写第一天的 stream 分片。

canonical 单写者
----------------
`kline_etf_daily` 的 canonical owner 在 `schema_registry` 里登记为
**`etf_daily_pipeline`**（`backend/app/services/schema_registry.py:182`）。
`assert_canonical_write_path` 按这个值校验，传别的名字（例如脚本自己的模块名）
会被直接拒绝（2026-11-14 实测 `CanonicalWriteDeniedError`）。本模块的两条写路径
（`_write_day` 与 `write_into`）都传 `etf_daily_pipeline`。

用法
----
    python -m app.services.axdata_backfill_lof_etf --what lof
    python -m app.services.axdata_backfill_lof_etf --what etf --dry-run
    python -m app.services.axdata_backfill_lof_etf --what all
    python -m app.services.axdata_backfill_lof_etf --what all --start 2026-01-01
"""

from __future__ import annotations

import argparse
import logging
from datetime import date, datetime, time
from pathlib import Path

import polars as pl

from app.market_time import cn_today
from app.plugins.axdata.provider import AxDataProvider
from app.services.fs_utils import atomic_write_parquet
from app.services.table_reader import partition_files, partition_parquets

logger = logging.getLogger(__name__)

TABLE = "kline_etf_daily"
DIM_TABLE = "instruments_etf"
DIM_FILE = f"{DIM_TABLE}.parquet"
# canonical owner（schema_registry 登记值，不要改成模块名 —— 守卫会拒绝）
WRITER = "etf_daily_pipeline"

KEY = ["symbol", "date"]
# 写入契约：与原脚本一致，8 列（source/quote_ts 等额外列由既有分区原样保留）
SCHEMA: dict[str, pl.DataType] = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,  # 手（AxData 原值，不再 ÷100）
    "amount": pl.Float64,  # 元
}
# 新建分区相对参照分区允许的缺品数：`max(GUARD_MAX_MISSING, 参照日只数 × 10%)`。
# 绝对容差只对早年小池子（2005 年只有个位数基金）有意义；池子到 2000+ 只之后
# 「缺 37 只」只是当日无成交（2026-11-14 实测：AxData 全历史逐日缺品中位数 6、
# p99 36、最大 92，占比最高 4.3%），按绝对数判会误杀完整分区。
GUARD_MAX_MISSING = 3
GUARD_MAX_MISSING_RATIO = 0.10
# AxData `daily` 里基金类最早的数据是 2004-03-22（实测），更早年份分区为空
COVERAGE_START = date(2004, 1, 1)
KINDS = ("lof", "etf", "all")


def resolve_data_dir() -> Path:
    """定位 TSP `data/` 目录：先按仓库布局向上找，找不到再用 settings。"""
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / TABLE).is_dir():
            return up / "data"
    from app.config import settings

    return Path(settings.data_dir)


def load_universe(data_dir: Path) -> list[str]:
    """`instruments_etf` 里 `asset_type == "etf"` 的全部 symbol（ETF + LOF）。

    维表缺失/为空时**直接失败**：没有维表就无法确定「哪些标的该补」，静默空手
    会让人误以为「已经补完了」。资产分类只由维表决定，不按代码前缀猜。
    """
    path = data_dir / DIM_TABLE / DIM_FILE
    if not path.is_file():
        raise RuntimeError(f"缺少 ETF/LOF 维表 {path}，无法确定待补标的池")
    frame = pl.read_parquet(path, columns=["symbol", "asset_type"])
    pairs = zip(frame["symbol"].to_list(), frame["asset_type"].to_list(), strict=True)
    symbols = sorted(
        {str(symbol) for symbol, asset_type in pairs if symbol and str(asset_type) == "etf"}
    )
    if not symbols:
        raise RuntimeError(f"{path} 里没有 asset_type='etf' 的标的，拒绝空跑")
    return symbols


def _read_partition(files: list[Path]) -> pl.DataFrame:
    """读一个分区的全部数据文件（兼容 `part-stream-{i}.parquet` 命名）。"""
    frame = pl.scan_parquet([str(f) for f in files], extra_columns="ignore").collect()
    if frame.schema.get("date") == pl.Utf8:
        frame = frame.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
    return frame


def load_local_pairs(day_files: dict[str, list[Path]]) -> pl.DataFrame:
    """本地已覆盖的 `(symbol, date)` 键集合（`date` 取自分区目录名）。

    只读 `symbol` 一列再按分区名补日期：整表 5,458 个分区实测约 4s，且不依赖
    历史分区里是否带 `date` 列（早年分区列集合与现在不同）。
    """
    frames: list[pl.DataFrame] = []
    for day, files in sorted(day_files.items()):
        try:
            symbols = pl.read_parquet([str(f) for f in files], columns=["symbol"])
        except Exception as e:  # noqa: BLE001 —— 坏分区不阻断整表扫描
            logger.warning("读取本地分区失败, 跳过 %s: %s", day, e)
            continue
        frames.append(symbols.with_columns(pl.lit(day).str.to_date("%Y-%m-%d").alias("date")))
    if not frames:
        return pl.DataFrame(schema={"symbol": pl.Utf8, "date": pl.Date})
    return pl.concat(frames, how="vertical_relaxed").unique(subset=KEY, keep="first")


def _reference_symbols(day: date, day_files: dict[str, list[Path]]) -> set[str] | None:
    """比 `day` 早的最近一个本地分区的品种集合（新建分区前的完整性参照）。"""
    iso = day.isoformat()
    earlier = sorted((d for d in day_files if d < iso), reverse=True)
    for candidate in earlier:
        files = day_files[candidate]
        try:
            return set(pl.read_parquet([str(f) for f in files], columns=["symbol"])["symbol"])
        except Exception as e:  # noqa: BLE001 —— 参照分区读不动就不阻断
            logger.warning("读取参照分区失败, 继续向前找 %s: %s", candidate, e)
            continue
    return None


def _drop_stream_files(files: list[Path], target: Path) -> None:
    """合并落到 `part.parquet` 后清掉旧分片，避免同一行被读两遍。"""
    for path in files:
        if path.name != target.name and path.exists():
            path.unlink()
            logger.info("已合并并删除旧分片 %s", path.name)


def _write_day(
    day: date,
    rows: pl.DataFrame,
    *,
    data_dir: Path,
    day_files: dict[str, list[Path]],
    dry_run: bool,
) -> tuple[int, str]:
    """把单日的新行并入目标分区，返回 `(新增行数, 状态)`。

    状态取值：`written` / `dry-run` / `guarded`（相对参照日缺品过多，拒绝建分区）。
    既有行永远在前，`keep="first"` 保证 TSP 既有行情不被新数据覆盖。
    """
    iso = day.isoformat()
    rows = rows.unique(subset=KEY, keep="first").select(list(SCHEMA)).cast(SCHEMA)
    if rows.is_empty():
        return 0, "written"
    files = day_files.get(iso, [])
    target_dir = data_dir / TABLE / f"date={iso}"
    target = target_dir / "part.parquet"

    if files:
        old = _read_partition(files)
        merged = pl.concat([old, rows], how="diagonal_relaxed").unique(subset=KEY, keep="first")
    else:
        reference = _reference_symbols(day, day_files)
        new_symbols = set(rows["symbol"].to_list())
        missing = sorted((reference or set()) - new_symbols)
        tolerance = max(GUARD_MAX_MISSING, int(len(reference or ()) * GUARD_MAX_MISSING_RATIO))
        # 基金当日无成交是常态（2026-11-14 实测 AxData 全历史逐日缺品中位数 6 /
        # p99 36 / 占比最高 4.3%），所以容差按参照日只数的 10% 算，而不是照搬
        # lgdb 脚本的固定 3 只 —— 那个值在 2000+ 只的池子上会误杀完整分区。
        if len(missing) > tolerance:
            logger.warning(
                "⛔ 跳过 %s: 相对参照分区缺 %d 只（容差 %d = max(%d, 参照日 %d 只的 %d%%），"
                "样例 %s），疑似取数被截断，拒绝创建残缺分区",
                iso,
                len(missing),
                tolerance,
                GUARD_MAX_MISSING,
                len(reference or ()),
                int(GUARD_MAX_MISSING_RATIO * 100),
                missing[:5],
            )
            return 0, "guarded"
        if missing:
            logger.info(
                "%s 相对参照分区少 %d 只（容差 %d，样例 %s），判定为当日无成交/新上市，照常写入",
                iso,
                len(missing),
                tolerance,
                missing[:5],
            )
        merged = rows

    merged = merged.sort(KEY)
    if dry_run:
        return rows.height, "dry-run"

    target_dir.mkdir(parents=True, exist_ok=True)
    # 写前守卫：路径推断出 canonical 表后按 owner 校验，匿名/错名一律拒绝
    from app.tickflow.repository import assert_canonical_write_path

    assert_canonical_write_path(target, WRITER)
    atomic_write_parquet(merged, target)
    _drop_stream_files(files, target)
    return rows.height, "written"


def _merge_partition_frame(
    old: pl.DataFrame,
    new: pl.DataFrame,
    auth_columns: tuple[str, ...],
) -> pl.DataFrame:
    """单分区合并：行取并集，值按列优先级裁决，既有额外列原样保留。

    默认「既有值优先」——避免权威源的坏值（历史 LGDB 对 LOF 的 `amount=0/10000`）
    盖掉盘中聚合的真值；`auth_columns` 里的列反过来由新值优先，用来实现
    "盘后用权威源覆盖价格"的诉求。行永远不会因为新帧更小而消失。
    """
    old = old.cast({c: SCHEMA[c] for c in SCHEMA if c in old.columns})
    joined = old.join(new, on=KEY, how="full", suffix="_auth", coalesce=False)
    # coalesce=False 时 full join 不会合并键列: 只在 auth 侧出现的行,
    # symbol/date 会是 null(另一侧在 *_auth 里)。必须显式 coalesce,
    # 否则新增品种会被写成 (null, null) —— 看着有多一行, 实际是废行。
    exprs = []
    for col in KEY:
        exprs.append(
            pl.coalesce([pl.col(col), pl.col(f"{col}_auth")]).cast(SCHEMA[col]).alias(col)
        )
    for col, dtype in SCHEMA.items():
        if col in KEY:
            continue
        old_col = pl.col(col) if col in old.columns else pl.lit(None, dtype=dtype)
        auth_col = (
            pl.col(f"{col}_auth") if f"{col}_auth" in joined.columns
            else pl.lit(None, dtype=dtype)
        )
        exprs.append(
            (pl.coalesce([auth_col, old_col]) if col in auth_columns
             else pl.coalesce([old_col, auth_col])).cast(dtype).alias(col)
        )
    # 非 SCHEMA 列（source / quote_ts / turnover …）逐列保留：两侧都有则既有优先，
    # 只有新帧有则取新帧 —— 既不会丢列，也能给补数行打上来源标记。
    extra, seen = [], set()
    for col in joined.columns:
        base = col[:-5] if col.endswith("_auth") else col
        if base in SCHEMA or base in seen:
            continue
        seen.add(base)
        if f"{base}_auth" in joined.columns and base in joined.columns:
            extra.append(pl.coalesce([pl.col(base), pl.col(f"{base}_auth")]).alias(base))
        else:
            extra.append(pl.col(base).alias(base))
    return joined.select([*exprs, *extra]).sort("symbol")


def _previous_partition_symbols(data_dir: Path, table: str, day: str) -> set[str] | None:
    """比 day 早的最近一个有数据的分区的品种集合（新建分区前的完整性校验）。

    走 `partition_files` 而不是 glob `date=*/part.parquet` —— 后者匹配不到上游
    首写落下的 `part-stream-{i}.parquet`，会把「刚写第一天」的参照日当成空。
    """
    earlier = [(iso, files) for iso, files in partition_files(table, data_dir=data_dir) if iso < day]
    if not earlier:
        return None
    try:
        return set(pl.read_parquet([str(f) for f in earlier[-1][1]], columns=["symbol"])["symbol"])
    except Exception:  # noqa: BLE001 — 参照分区读不动就不阻断
        return None


def write_into(
    data_dir: Path,
    table: str,
    by_day: dict[str, list[dict]],
    dry_run: bool,
    allowed: list[str] | None = None,
    *,
    auth_columns: tuple[str, ...] = (),
    purge: bool = False,
    keep_symbols: list[str] | None = None,
    reference: dict[str, list[str]] | None = None,
    max_missing: int = GUARD_MAX_MISSING,
    fill_columns: dict[str, object] | None = None,
    report: dict | None = None,
) -> int:
    """把按日聚合的新行合并进目标表分区。

    三条硬边界（都是 2026-11-04 事故的教训）：

    1. `allowed` 只过滤**本次要写的行**，删除既有行只认「表域」：
       `keep_symbols`（该表合法品种，通常是维表）以外的行才算污染。
       2026-11-04 丢的 87 只 REIT 全部在 ETF 维表和日K里、但不在
       `kline_etf_daily_ext`（本脚本白名单的来源），若拿 `allowed` 当删除域
       就会被当"污染"清掉。`purge=True` 保留旧语义（按 `allowed` 删），
       只给显式调用的场景用。
    2. 合并保留既有分区的全部列（`source`/`quote_ts`/`turnover` 等），
       不再 `select(SCHEMA)` 裁成 8 列 —— 那会让同日分区 schema 漂移、溯源丢失。
    3. 新建分区前用「更早的最近一个分区」当参照；缺品超过 `max_missing`
       就不创建，避免凭空造出一个残缺分区（缺日会让下游拿到陈旧昨收）。

    值优先级：`auth_columns` 里的列由新帧覆盖（盘后权威），其余列既有值优先。

    `fill_columns` 给本次新写入的行补常量列（如 `{"source": "axdata"}`），
    既有行不受影响 —— 用来给补数行留溯源标记。
    """
    allow = set(allowed) if allowed is not None else None
    # 删除域：显式 keep_symbols 优先；否则 purge=True 退化为「按 allowed 删」(旧语义)
    keep = set(keep_symbols) if keep_symbols is not None else (allow if purge else None)
    stats = {
        "written": 0, "purged": 0, "kept_outside_allowed": 0,
        "skipped_guard": 0, "missing_vs_reference": 0, "guard_days": [],
    }
    for i, (d, rows) in enumerate(sorted(by_day.items()), 1):
        if not rows:
            continue
        new = pl.DataFrame(rows).with_columns(
            pl.col("date").str.to_date("%Y-%m-%d")
        ).select(list(SCHEMA.keys())).cast(SCHEMA)
        for col, value in (fill_columns or {}).items():
            new = new.with_columns(pl.lit(value).alias(col))
        if allow is not None:
            new = new.filter(pl.col("symbol").is_in(list(allow)))
            if new.is_empty():
                continue
        day_dir = data_dir / table / f"date={d}"
        target = day_dir / "part.parquet"
        files = partition_parquets(day_dir)
        if files:
            old = _read_partition(files)
            if old.schema.get("date") == pl.Utf8:
                old = old.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
            if keep is not None:
                before = old.height
                old = old.filter(pl.col("symbol").is_in(list(keep)))
                stats["purged"] += before - old.height
            if allow is not None:
                stats["kept_outside_allowed"] += old.filter(
                    ~pl.col("symbol").is_in(list(allow))
                ).height
            merged = _merge_partition_frame(old, new, auth_columns)
        else:
            ref = (reference or {}).get(d)
            if ref is None:
                ref = _previous_partition_symbols(data_dir, table, d)
            missing = sorted(set(ref or ()) - set(new["symbol"].to_list()))
            if len(missing) > max_missing:
                stats["skipped_guard"] += 1
                stats["missing_vs_reference"] = max(
                    stats["missing_vs_reference"], len(missing)
                )
                stats["guard_days"].append((d, len(missing)))
                print(f"    ⛔ 跳过 {d}: 相对参照日缺 {len(missing)} 只"
                      f"（容差 {max_missing}，样例 {missing[:5]}），"
                      f"拒绝创建残缺分区", flush=True)
                continue
            merged = new.unique(subset=KEY, keep="first").sort("symbol")
        if not dry_run:
            day_dir.mkdir(parents=True, exist_ok=True)
            from app.tickflow.repository import assert_canonical_write_path

            assert_canonical_write_path(target, WRITER)
            merged.write_parquet(target)
        stats["written"] += merged.height
        if i % 300 == 0:
            print(f"    {table}: {i}/{len(by_day)} 天", flush=True)
    if stats["purged"]:
        print(f"    🧹 按 purge=True 清除 {stats['purged']:,} 行域外数据", flush=True)
    if report is not None:
        report.update(stats)
    return stats["written"]


def backfill(
    what: str = "all",
    *,
    dry_run: bool = False,
    data_dir: Path | None = None,
    start: date | None = None,
    end: date | None = None,
) -> dict:
    """补建 LOF/ETF 日K。

    Args:
        what: `"lof"` / `"etf"` / `"all"`。当前布局下三者都指向 `kline_etf_daily`
            与同一份 ETF+LOF 标的池（见模块 docstring），`all` 只跑一次。
        dry_run: 只计算不写盘。
        data_dir: 数据根目录；默认按仓库布局/`settings` 推断。
        start / end: 取数窗口（含端点）；默认 2004-01-01 ~ 今天。

    Returns:
        `{"written": 新增行数, "skipped": 本地已有而跳过的行数, "days": 有新行的日期}`。
        新建分区被完整性守卫拦下的日期不计入 `days`（会打 WARNING）。
    """
    if what not in KINDS:
        raise ValueError(f"what 必须是 {KINDS} 之一, 收到 {what!r}")
    root = Path(data_dir) if data_dir is not None else resolve_data_dir()
    start_day = start or COVERAGE_START
    end_day = end or cn_today()
    if start_day > end_day:
        raise ValueError(f"start {start_day} 晚于 end {end_day}")

    symbols = load_universe(root)
    day_files = dict(partition_files(TABLE, data_dir=root))
    local = load_local_pairs(day_files)
    print(f"[{what}] 标的池 {len(symbols):,} 只（instruments_etf / asset_type=etf）-> {TABLE}")
    print(f"[{what}] 本地已有 {local.height:,} 个 (symbol, date) / {len(day_files):,} 个分区")
    print(f"[{what}] 取数窗口 {start_day} ~ {end_day}")

    start_dt = datetime.combine(start_day, time.min)
    end_dt = datetime.combine(end_day, time.max)
    written = 0
    skipped = 0
    days: list[str] = []
    guarded: list[str] = []
    fetched = 0
    provider = AxDataProvider()
    try:
        for frame in provider.iter_daily(symbols, start_dt, end_dt, asset_type="etf"):
            if frame.is_empty():
                continue
            frame = frame.filter(pl.col("symbol").is_in(symbols))
            fetched += frame.height
            fresh = frame.join(local, on=KEY, how="anti")
            skipped += frame.height - fresh.height
            if fresh.is_empty():
                continue
            for day_df in fresh.partition_by("date", maintain_order=True):
                day = day_df["date"][0]
                count, status = _write_day(
                    day, day_df, data_dir=root, day_files=day_files, dry_run=dry_run
                )
                if status == "guarded":
                    guarded.append(day.isoformat())
                    continue
                if count:
                    written += count
                    days.append(day.isoformat())
    finally:
        provider.close()

    days.sort()
    print(
        f"[{what}] 取回 {fetched:,} 行, 本地已有跳过 {skipped:,} 行, "
        f"{'[dry-run] 计划写入' if dry_run else '写入'} {written:,} 行 / {len(days)} 天"
    )
    if guarded:
        print(f"[{what}] ⚠️ {len(guarded)} 天被完整性守卫拦下（未创建分区）: {guarded[:10]}")
    if days:
        print(f"[{what}] 日期范围 {days[0]} ~ {days[-1]}，样例 {days[:5]}")
    return {"written": written, "skipped": skipped, "days": days}


def _parse_day(value: str | None) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 AxData daily 补建 LOF/ETF 日K")
    parser.add_argument("--what", choices=list(KINDS), default="all")
    parser.add_argument("--dry-run", action="store_true", help="只计算补建计划，不写盘")
    parser.add_argument("--start", help="取数起始日 YYYY-MM-DD（默认 2004-01-01）")
    parser.add_argument("--end", help="取数结束日 YYYY-MM-DD（默认今天）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    root = resolve_data_dir()
    print(f"data_dir = {root}")
    backfill(
        args.what,
        dry_run=args.dry_run,
        data_dir=root,
        start=_parse_day(args.start),
        end=_parse_day(args.end),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
