"""维表状态派生（listed / suspended / delisted / placeholder）。

只根据维表名称与最近 N 个交易日的实际落盘品种推导，不删除任何历史行。
`is_tradable` 只排除有明确证据的标的：

- 名称含“退市 / 终止上市” → `delisted`
- 名称含“认购款” → `placeholder`
- 最近窗口内从未出现且名称含 ST → `suspended`
- 尚未到上市日 → `listed` 但 `is_tradable=False`

其余未出现的标的一律保持 `listed` + `is_tradable=True`，让真实的数据缺口继续
以覆盖率问题暴露出来，而不是被“状态推导”静默降级。
"""

from __future__ import annotations

from pathlib import Path

import polars as pl

from app.services.table_reader import read_table, recent_available_days

STATUS_LISTED = "listed"
STATUS_SUSPENDED = "suspended"
STATUS_DELISTED = "delisted"
STATUS_PLACEHOLDER = "placeholder"

SOURCE_COVERED = "covered"
SOURCE_PROVIDER_UNSUPPORTED = "provider_unsupported"
SOURCE_NO_RECENT_DATA = "no_recent_data"

FAMILY_TABLES: dict[str, tuple[str, str]] = {
    "stock": ("instruments", "kline_daily"),
    "etf": ("instruments_etf", "kline_etf_daily"),
    "index": ("instruments_index", "kline_index_daily"),
}

_ST_PATTERN = r"(?i)\*?ST"


def recent_symbols(
    data_dir: Path,
    table: str,
    *,
    last: int = 25,
) -> tuple[set[str], str | None]:
    """最近 N 个 date= 分区里出现过的 symbol 并集与最新日期。

    分区选择要求「确实有数据文件」：空壳目录不能算一天，否则 `latest_day` 会
    报出一个根本没有数据的日期，停牌推断整段失真。
    """
    days = recent_available_days(table, max(last, 1), data_dir=data_dir)
    if not days:
        return set(), None
    symbols: set[str] = set()
    for day in days:
        try:
            frame = read_table(
                table, day, day, phase="canonical",
                columns=["symbol"], data_dir=data_dir,
            )
            symbols.update(frame.get_column("symbol").cast(pl.Utf8).to_list())
        except Exception:  # noqa: BLE001 — 单表坏分区不能让整个派生失败
            continue
    return symbols, days[-1]


def derive_status(
    frame: pl.DataFrame,
    *,
    appeared: set[str],
    latest_day: str | None = None,
    infer_suspended: bool = True,
) -> pl.DataFrame:
    """给维表补 `status` / `is_tradable` 两列，不修改行数。"""
    if "symbol" not in frame.columns:
        raise ValueError("维表缺少 symbol 列")
    if frame.is_empty():
        return frame.with_columns(
            pl.Series("status", [], dtype=pl.Utf8),
            pl.Series("is_tradable", [], dtype=pl.Boolean),
        )

    name = (
        pl.col("name").cast(pl.Utf8).fill_null("")
        if "name" in frame.columns
        else pl.lit("")
    )
    delisted = name.str.contains("退市", literal=True) | name.str.contains(
        "终止上市", literal=True
    )
    placeholder = name.str.contains("认购款", literal=True)
    in_window = pl.col("symbol").cast(pl.Utf8).is_in(sorted(appeared))
    suspended = (
        in_window.not_() & name.str.contains(_ST_PATTERN)
        if infer_suspended
        else pl.lit(False)
    )

    pending = pl.lit(False)
    if latest_day and "listing_date" in frame.columns:
        pending = (
            pl.col("listing_date").cast(pl.Utf8).fill_null("") > pl.lit(latest_day)
        ) & in_window.not_()

    status = (
        pl.when(delisted)
        .then(pl.lit(STATUS_DELISTED))
        .when(placeholder)
        .then(pl.lit(STATUS_PLACEHOLDER))
        .when(in_window)
        .then(pl.lit(STATUS_LISTED))
        .when(suspended)
        .then(pl.lit(STATUS_SUSPENDED))
        .otherwise(pl.lit(STATUS_LISTED))
    )
    is_tradable = (status == pl.lit(STATUS_LISTED)) & pending.not_()
    return frame.with_columns(
        status.alias("status"),
        is_tradable.alias("is_tradable"),
    )


def derive_index_coverage(
    frame: pl.DataFrame,
    *,
    appeared: set[str],
    provider: str | None = None,
) -> pl.DataFrame:
    """指数维表补 `status` / `is_tradable` / `source_coverage`。

    指数没有停牌/退市语义，分母偏高来自**数据源不覆盖**。这里只把「最近窗口
    内从未出现」的指数移出可交易分母，并把原因写进 `source_coverage`：

    - `.BJ` 且当前日K源是 fuyao → `provider_unsupported`（插件明确过滤）；
    - 其余从未出现在窗口内的 → `no_recent_data`（观测到的源缺口）；
    - 窗口内出现过 → `covered`。

    不使用静态代码清单硬编码“不支持”，避免上游补源后还要改代码。品种回归
    由 `data_integrity.symbol_regression` 独立检测，分母收缩不会掩盖突然丢品种。
    """
    if "symbol" not in frame.columns:
        raise ValueError("维表缺少 symbol 列")
    if frame.is_empty():
        return frame.with_columns(
            pl.Series("status", [], dtype=pl.Utf8),
            pl.Series("is_tradable", [], dtype=pl.Boolean),
            pl.Series("source_coverage", [], dtype=pl.Utf8),
        )

    symbol = pl.col("symbol").cast(pl.Utf8)
    in_window = symbol.is_in(sorted(appeared))
    fuyao_skips_bj = (
        (str(provider or "").lower() == "fuyao") & symbol.str.to_uppercase().str.ends_with(".BJ")
    )
    source_coverage = (
        pl.when(fuyao_skips_bj)
        .then(pl.lit(SOURCE_PROVIDER_UNSUPPORTED))
        .when(in_window.not_())
        .then(pl.lit(SOURCE_NO_RECENT_DATA))
        .otherwise(pl.lit(SOURCE_COVERED))
    )
    return frame.with_columns(
        pl.lit(STATUS_LISTED).alias("status"),
        in_window.alias("is_tradable"),
        source_coverage.alias("source_coverage"),
    )


def apply_instrument_status(
    data_dir: Path,
    family: str,
    frame: pl.DataFrame,
    *,
    last: int = 25,
    provider: str | None = None,
) -> pl.DataFrame:
    """同步写盘前的统一入口：按最近 N 个日K分区派生状态列。

    没有历史分区时**原样返回**——新建部署不能因为“没数据”把所有 ST/指数
    标成不可交易。指数只看最新分区：源能力变化（如 2026-11-04 fuyao 接管后
    固定少 31 只）必须在当日分母里体现，25 日并集会把这些缺失永久掩盖。
    """
    if family not in FAMILY_TABLES:
        raise ValueError(f"未知资产族: {family}")
    _, kline = FAMILY_TABLES[family]
    # 指数没有停牌语义，用最新分区；股票/ETF 用 25 日并集覆盖停牌。
    window = 1 if family == "index" else last
    appeared, latest_day = recent_symbols(data_dir, kline, last=window)
    if latest_day is None:
        return frame
    if family == "index":
        return derive_index_coverage(frame, appeared=appeared, provider=provider)
    return derive_status(
        frame,
        appeared=appeared,
        latest_day=latest_day,
        infer_suspended=True,
    )


def summarize(frame: pl.DataFrame) -> dict:
    """状态分布与可交易数，供 dry-run 输出。"""
    if frame.is_empty() or "status" not in frame.columns:
        return {"rows": frame.height, "tradable": 0, "status": {}}
    counts = (
        frame.group_by("status").len().sort("status").rows()
    )
    tradable = int(frame.filter(pl.col("is_tradable").fill_null(False)).height)
    return {
        "rows": frame.height,
        "tradable": tradable,
        "excluded": frame.height - tradable,
        "status": {str(status): int(count) for status, count in counts},
    }
