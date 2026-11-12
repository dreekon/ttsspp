"""`adj_factor_etf` 的唯一合并写入实现（阶段 0 的 0-5）。

## 为什么需要单独一个模块

`data/adj_factor_etf/all.parquet` 曾经有**三个**写者，各写各的列宽和去重方向：

| 写者 | 列数 | 去重 | 触发 |
| :--- | ---: | :--- | :--- |
| `kline_sync._merge_adj_factor_store` | 8（规范 3 + 明细 5） | `keep="last"` | 每日 19:00 流水线 |
| `services/etf_adj_factor_derive.main` | 4（规范 3 + `source`） | `keep="first"` | 手工 CLI |
| `scripts/trading/scripts/collect_etf_adj_factor.py` | **3** | `keep="first"` | launchd 19:45 |

第三个写者最要命：它用
`existing.select(["symbol", "trade_date", "ex_factor"])` 取存量，于是每次写盘都把
前两个写者回填的 5 个明细列（`dividend`/`bonus`/`allot`/`allot_price`/`prev_close`）
和 `source` **整列删掉**。2026-11-06 19:46 盘上文件正是这样变成 3 列的，
`schema_audit` 至今报 `missing=['source'] order=drift`。11-07 起该脚本每次都在
写盘前崩（trading venv 无 `pydantic_settings`，而它要 import
`app.tickflow.repository` 拿写者守卫），11-11 恰好 0 个事件提前 return，
于是「连续 4 天写失败」被一条 `rc=0` 掩盖。

## 合并语义：按来源排信任，不按到达顺序

旧实现里 `keep="first"` 和 `keep="last"` 谁对，取决于**谁最后跑**——同一个
(symbol, trade_date) 的取值会随执行顺序翻转。本模块改成按 `source` 定信任序：

    provider(0) < derived_split(1) < derived / derived_lgdb(2) < legacy(3) < 未知(3)

高信任永远赢，与到达顺序无关。同信任级的冲突才由 `prefer` 决定（provider 侧
重跑取 `"new"`，推导侧补缺口取 `"existing"`）。这样「先跑流水线再跑采集」和
「先跑采集再跑流水线」得到**逐字节相同**的结果，这正是审核要求的验收判据。

`source` 为 null 的行按 `provider` 处理：只有 provider 同步会不写 `source`
（`kline_sync` 只选规范 3 列 + 明细 5 列），null 因此等价于「来源是数据源本身」。

## 依赖约束

本模块只依赖 `polars` + `app.services.schema_registry`（后者也只依赖 polars），
所以 `scripts/trading/scripts/collect_etf_adj_factor.py` 在 **trading venv**
（有 requests、无 pydantic-settings）里也能导入。写者守卫不 import
`app.tickflow.repository`（那会拉 `app.config` → pydantic），而是先用
`schema_registry.owner_of` 做同样的比对；能导入 repository 时再叠加它的守卫，
两条都过才写盘。

股票侧 `adj_factor` 仍由 `kline_sync._merge_adj_factor_store` 写（那是上游文件，
本地只登记了 patch point，不改它的调用面）。
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Literal

import polars as pl

from app.services.schema_registry import TABLES, owner_of

logger = logging.getLogger(__name__)

Prefer = Literal["existing", "new"]

ADJ_BASE_COLS: tuple[str, ...] = ("symbol", "trade_date", "ex_factor")

#: 除权事件明细列。与 `kline_sync.ADJ_DETAIL_COLS` 必须一致 —— 那边是上游文件，
#: 本模块不能 import（会拉进 httpx/pydantic），所以各存一份，由
#: `test_adj_factor_store.py::test_detail_cols_match_kline_sync` 守住不许漂移。
ADJ_DETAIL_COLS: tuple[str, ...] = (
    "dividend", "bonus", "allot", "allot_price", "prev_close",
)

#: 来源信任序，数字越小越可信。`derived` 与 `derived_lgdb` 同级：两者都是
#: 「用除权参考价反推」，只是反推所依据的源表不同（ext / LGDB），可信度一样。
SOURCE_RANK: dict[str, int] = {
    "provider": 0,
    "derived_split": 1,
    "derived": 2,
    "derived_lgdb": 2,
    "legacy": 3,
}

#: 未知来源按最低信任处理：宁可让陌生行被覆盖，也不让它盖掉 provider 值。
_UNKNOWN_RANK = 3

_DTYPES: dict[str, pl.DataType] = {
    "symbol": pl.String,
    "trade_date": pl.Date,
    "ex_factor": pl.Float64,
    **{name: pl.Float64 for name in ADJ_DETAIL_COLS},
    "source": pl.String,
}


def _empty() -> pl.DataFrame:
    return pl.DataFrame(
        {name: pl.Series(name, [], dtype=dtype) for name, dtype in _DTYPES.items()}
    )


def align(frame: pl.DataFrame) -> pl.DataFrame:
    """补齐规范列 + 明细列 + `source`，固定列序；额外列保留在末尾。

    **绝不 `select` 掉调用方带来的列**：那正是 0-5 的原始缺陷（采集脚本按 3 列
    取存量，一次写盘把明细列删干净）。
    """
    if frame.height == 0:
        return _empty()
    out = frame
    for name, dtype in _DTYPES.items():
        if name in out.columns:
            out = out.with_columns(pl.col(name).cast(dtype, strict=False).alias(name))
        else:
            out = out.with_columns(pl.lit(None, dtype=dtype).alias(name))
    extra = [name for name in out.columns if name not in _DTYPES]
    return out.select([*_DTYPES, *extra])


def merge(
    existing: pl.DataFrame,
    new: pl.DataFrame,
    *,
    prefer: Prefer = "new",
) -> pl.DataFrame:
    """按 (symbol, trade_date) 合并，来源信任序优先，同级冲突由 `prefer` 决定。

    `prefer="new"` —— provider 侧重跑：同来源的新值覆盖旧值（修正是常态）；
    `prefer="existing"` —— 推导侧补缺口：同来源已有值不被覆盖（幂等重跑）。
    """
    existing = align(existing)
    new = align(new)
    if new.height == 0:
        return existing.sort(["symbol", "trade_date"])
    if existing.height == 0:
        return new.sort(["symbol", "trade_date"])

    # 到达顺序编码成 _ord（存量 0 / 新到 1），同信任级冲突时据此定胜负。
    def _tag(frame: pl.DataFrame, order: int) -> pl.DataFrame:
        return frame.with_columns(
            pl.col("source").fill_null("provider").alias("_src"),
            pl.lit(order, dtype=pl.Int8).alias("_ord"),
        )

    combined = pl.concat(
        [_tag(existing, 0), _tag(new, 1)], how="diagonal_relaxed",
    ).with_columns(
        pl.col("_src")
        .replace_strict(SOURCE_RANK, default=_UNKNOWN_RANK, return_dtype=pl.Int8)
        .alias("_rank"),
    )
    # _ord 0=存量 / 1=新到；prefer="new" 时新值排前（keep="first" 即取新值）。
    descending = [False, False, False, prefer == "new"]
    return (
        combined.sort(["symbol", "trade_date", "_rank", "_ord"], descending=descending)
        .unique(subset=["symbol", "trade_date"], keep="first")
        .with_columns(pl.col("source").fill_null("provider"))
        .drop(["_src", "_rank", "_ord"])
        .sort(["symbol", "trade_date"])
    )


def _table_for_path(path: Path | str) -> str | None:
    """从磁盘路径推断 canonical 表名（与 `repository.canonical_table_for_path` 同义）。

    不能直接复用那个函数：它在 `app.tickflow.repository` 里，import 会拉起
    `app.config` → `pydantic_settings`，trading venv 没有。两处一致性由
    `test_table_for_path_matches_repository` 守住。
    """
    for part in Path(path).parts:
        schema = TABLES.get(part)
        if schema is not None and schema.layer == "canonical":
            return part
    return None


def _denied_error() -> type[Exception]:
    try:
        from app.tickflow.repository import CanonicalWriteDeniedError
    except ModuleNotFoundError:  # trading venv：无 pydantic_settings
        return PermissionError
    return CanonicalWriteDeniedError


def assert_owner(path: Path | str, writer: str | None) -> None:
    """canonical 单写者守卫。匿名（`writer=None`）一律拒绝，不留「忘传即绕过」的后门。"""
    table = _table_for_path(path)
    if table is None:
        return
    owner = owner_of(table)
    if owner is None:
        return
    if writer != owner:
        raise _denied_error()(
            f"{table} 的 canonical owner 是 {owner!r}，拒绝 {writer!r} 写入"
        )
    # 能导入时再叠一层 repository 的守卫：那份是权威实现，将来若加了路径/表名
    # 之外的规则（例如 generation 检查），这里自动跟上。
    try:
        from app.tickflow.repository import assert_canonical_write_path
    except ModuleNotFoundError:
        return
    assert_canonical_write_path(path, writer, table=table)


def _atomic_write(df: pl.DataFrame, out: Path) -> None:
    """临时文件 + 原子替换。临时名带随机后缀，两个进程并发写不会交错。"""
    tmp = out.with_name(f"{out.name}.{uuid.uuid4().hex[:8]}.tmp")
    df.write_parquet(tmp)
    for attempt in range(10):
        try:
            os.replace(tmp, out)
            return
        except PermissionError:  # Windows：读端仍持有句柄
            if attempt == 9:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.5)


def _changed_symbols(existing: pl.DataFrame, merged: pl.DataFrame) -> list[str]:
    """因子值真正变了的标的（新键，或 ex_factor 差 > 1e-9）。

    只补明细列不算变化：那不改变复权价格，不该触发 enriched 全市场重算。
    """
    if merged.height == 0:
        return []
    base = existing.select(["symbol", "trade_date", "ex_factor"])
    diffed = (
        merged.select(["symbol", "trade_date", "ex_factor"])
        .join(base, on=["symbol", "trade_date"], how="left", suffix="_old")
        .filter(
            pl.col("ex_factor_old").is_null()
            | ((pl.col("ex_factor") - pl.col("ex_factor_old")).abs() > 1e-9)
        )
    )
    return sorted(set(diffed["symbol"].to_list()))


def write(
    path: Path | str,
    new: pl.DataFrame,
    *,
    writer: str,
    prefer: Prefer = "new",
    existing: pl.DataFrame | None = None,
) -> tuple[pl.DataFrame, int, list[str]]:
    """读存量 → 合并 → 守卫 → 原子写。返回 (合并后全表, 新增行数, 因子变化标的)。

    与 `kline_sync._merge_adj_factor_store` 的返回形状对齐，便于两条路径共用
    调用方的日志与 enriched 局部重算逻辑。

    `existing` 可传入已读好的存量（调用方通常已为统计读过一次），省一次 IO。
    """
    path = Path(path)
    if existing is None:
        existing = pl.read_parquet(path) if path.exists() else _empty()
    before = existing.height
    merged = merge(existing, new, prefer=prefer)
    assert_owner(path, writer)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(merged, path)
    changed = _changed_symbols(existing, merged)
    logger.info(
        "adj_factor store %s: %d → %d 行 (%+d), %d 只因子变化, prefer=%s",
        path.name, before, merged.height, merged.height - before, len(changed), prefer,
    )
    return merged, merged.height - before, changed
