"""Parquet 数据表的最小契约注册表。

这里只登记 TSP 自己写入并长期消费的表，不追求覆盖所有历史文件。目标是让新写入
统一列名、类型和顺序，让读侧有稳定的具名选择依据，并让审计脚本能回答“哪些分区
已经漂移”。

历史分区不因本模块而被重写：老文件允许缺列/多列，读侧继续走
`scan_parquet_compat`；新写入由 `normalize_frame` 归一，审计脚本负责报告差异。
"""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl


@dataclass(frozen=True)
class TableSchema:
    """一张表的规范列与写入属性。

    `layer` / `owner` / `point_in_time` / `coverage_denominator` / `known_gaps`
    是数据架构元数据：读侧据此决定 canonical/live 路由，写侧据此校验单写者。
    默认值保持历史表可用，但新增表必须显式声明。
    """

    columns: tuple[tuple[str, pl.DataType], ...]
    partitioning: str
    primary_key: tuple[str, ...]
    write_semantics: str
    coverage_family: str | None = None
    allowed_extra: tuple[str, ...] = ()
    layer: str = "canonical"
    owner: str | None = None
    point_in_time: str = "unknown"
    coverage_denominator: str | None = None
    known_gaps: tuple[str, ...] = ()
    # live 表声明其对应的 canonical 表，供 gateway 做自动合并；canonical 表为 None。
    canonical_table: str | None = None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _dtype in self.columns)

    @property
    def dtypes(self) -> dict[str, pl.DataType]:
        return dict(self.columns)


def _schema(
    columns: list[tuple[str, pl.DataType]],
    *,
    partitioning: str,
    primary_key: tuple[str, ...],
    write_semantics: str,
    coverage_family: str | None = None,
    allowed_extra: tuple[str, ...] = (),
    layer: str = "canonical",
    owner: str | None = None,
    point_in_time: str = "unknown",
    coverage_denominator: str | None = None,
    known_gaps: tuple[str, ...] = (),
    canonical_table: str | None = None,
) -> TableSchema:
    return TableSchema(
        columns=tuple(columns),
        partitioning=partitioning,
        primary_key=primary_key,
        write_semantics=write_semantics,
        coverage_family=coverage_family,
        allowed_extra=allowed_extra,
        layer=layer,
        owner=owner,
        point_in_time=point_in_time,
        coverage_denominator=coverage_denominator,
        known_gaps=known_gaps,
        canonical_table=canonical_table,
    )


_F64 = pl.Float64
_I64 = pl.Int64
_U32 = pl.UInt32
_STR = pl.Utf8
_DATE = pl.Date
_BOOL = pl.Boolean


TABLES: dict[str, TableSchema] = {
    "kline_daily": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("quote_ts", _I64),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="stock",
        allowed_extra=("repair_source",),
        owner="daily_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments.tradable",
    ),
    "kline_daily_enriched": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("raw_close", _F64),
            ("raw_high", _F64),
            ("raw_low", _F64),
            ("turnover_rate", _F64),
            ("consecutive_limit_ups", _U32),
            ("consecutive_limit_downs", _U32),
            ("quote_ts", _I64),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="stock",
        owner="daily_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments.tradable",
    ),
    "kline_daily_ext": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("pre_close", _F64),
            ("ref_close", _F64),
            ("turnover", _F64),
            ("pct_chg", _F64),
            ("amplitude", _F64),
            ("is_st", _BOOL),
            ("vol_ratio", _F64),
            ("total_share", _I64),
            ("float_share", _I64),
            ("total_mv", _I64),
            ("float_mv", _I64),
            ("pe_ttm", _F64),
            ("pb", _F64),
            ("volume_hand", _F64),
            ("source", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="stock",
        owner="lgdb_ext_backfill",
        point_in_time="final_only",
        coverage_denominator="instruments.tradable",
    ),
    "kline_etf_daily": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("source", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="etf",
        allowed_extra=("repair_source",),
        owner="etf_daily_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments_etf.tradable",
    ),
    "kline_etf_enriched": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("raw_close", _F64),
            ("raw_high", _F64),
            ("raw_low", _F64),
            ("quote_ts", _I64),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="etf",
        owner="etf_daily_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments_etf.tradable",
    ),
    "kline_etf_daily_ext": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("pre_close", _F64),
            ("ref_close", _F64),
            ("turnover", _F64),
            ("pct_chg", _F64),
            ("amplitude", _F64),
            ("is_st", _BOOL),
            ("vol_ratio", _F64),
            ("total_share", _I64),
            ("float_share", _I64),
            ("total_mv", _I64),
            ("float_mv", _I64),
            ("pe_ttm", _F64),
            ("pb", _F64),
            ("volume_hand", _F64),
            ("source", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="etf",
        owner="lgdb_ext_backfill",
        point_in_time="final_only",
        coverage_denominator="instruments_etf.tradable",
    ),
    "kline_index_daily": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("quote_ts", _I64),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="index",
        allowed_extra=("repair_source",),
        owner="index_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments_index.tradable",
    ),
    # 独立备查表：TickFlow 日K全量镜像（股票/指数/ETF 三合一，2000-01-04 起）。
    # 与 kline_daily / kline_index_daily / kline_etf_daily 并存但**互不影响**：
    # 故意不登记进 data_catalog，读侧不会自动路由到这里（read_table 会按
    # canonical_only 读取并打 WARN），现有 pipeline / enriched / regime 一律不受影响。
    # 用途：数据源对比、axdata 出问题时的第一手证据、历史回补核对。
    # 比权威日K多两列 TickFlow 独有字段：trade_time（秒级时间）、name（标的名）。
    "kline_daily_tickflow": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("quote_ts", _I64),
            ("trade_time", _STR),
            ("name", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family=None,
        owner="tickflow_backfill",
        point_in_time="final_only",
    ),
    "kline_index_enriched": _schema(
        [
            ("symbol", _STR),
            ("date", _DATE),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("raw_close", _F64),
            ("raw_high", _F64),
            ("raw_low", _F64),
            ("quote_ts", _I64),
        ],
        partitioning="date",
        primary_key=("symbol", "date"),
        write_semantics="merge",
        coverage_family="index",
        owner="index_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments_index.tradable",
    ),
    "kline_minute": _schema(
        [
            ("symbol", _STR),
            ("datetime", pl.Datetime("us")),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("source", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "datetime"),
        write_semantics="merge",
        owner="minute_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments.tradable",
    ),
    "kline_etf_minute": _schema(
        [
            ("symbol", _STR),
            ("datetime", pl.Datetime("us")),
            ("open", _F64),
            ("high", _F64),
            ("low", _F64),
            ("close", _F64),
            ("volume", _F64),
            ("amount", _F64),
            ("source", _STR),
        ],
        partitioning="date",
        primary_key=("symbol", "datetime"),
        write_semantics="merge",
        owner="minute_pipeline",
        point_in_time="final_only",
        coverage_denominator="instruments_etf.tradable",
    ),
    "adj_factor": _schema(
        [
            ("symbol", _STR),
            ("trade_date", _DATE),
            ("ex_factor", _F64),
            ("dividend", _F64),
            ("bonus", _F64),
            ("allot", _F64),
            ("allot_price", _F64),
            ("prev_close", _F64),
        ],
        partitioning="single",
        primary_key=("symbol", "trade_date"),
        write_semantics="merge",
        coverage_family="stock",
        owner="adj_factor_sync",
        point_in_time="final_only",
    ),
    "adj_factor_etf": _schema(
        [
            ("symbol", _STR),
            ("trade_date", _DATE),
            ("ex_factor", _F64),
            ("source", _STR),
        ],
        partitioning="single",
        primary_key=("symbol", "trade_date"),
        write_semantics="merge",
        coverage_family="etf",
        owner="etf_adj_factor_derive",
        point_in_time="final_only",
        known_gaps=("etf_adj_factor_partial",),
    ),
    "instruments": _schema(
        [
            ("symbol", _STR),
            ("name", _STR),
            ("code", _STR),
            ("exchange", _STR),
            ("region", _STR),
            ("type", _STR),
            ("listing_date", _STR),
            ("total_shares", _F64),
            ("float_shares", _F64),
            ("tick_size", _F64),
            ("limit_up", _F64),
            ("limit_down", _F64),
            ("as_of", _DATE),
        ],
        partitioning="single",
        primary_key=("symbol",),
        write_semantics="overwrite",
        allowed_extra=("status", "is_tradable", "source_coverage"),
        layer="dimension",
        owner="instrument_sync",
        point_in_time="reference",
    ),
    "instruments_etf": _schema(
        [
            ("symbol", _STR),
            ("name", _STR),
            ("code", _STR),
            ("asset_type", _STR),
        ],
        partitioning="single",
        primary_key=("symbol",),
        write_semantics="overwrite",
        allowed_extra=("status", "is_tradable", "source_coverage"),
        layer="dimension",
        owner="instrument_sync",
        point_in_time="reference",
    ),
    "instruments_index": _schema(
        [
            ("symbol", _STR),
            ("name", _STR),
            ("code", _STR),
            ("asset_type", _STR),
        ],
        partitioning="single",
        primary_key=("symbol",),
        write_semantics="overwrite",
        allowed_extra=("status", "is_tradable", "source_coverage"),
        layer="dimension",
        owner="instrument_sync",
        point_in_time="reference",
    ),
    "fund_nav": _schema(
        [
            ("code", _STR),
            ("date", _DATE),
            ("nav", _F64),
            ("acc_nav", _F64),
            ("source", _STR),
            ("created_at", _STR),
        ],
        partitioning="single",
        primary_key=("code", "date"),
        write_semantics="merge",
        owner="nav_collector",
        point_in_time="final_only",
        known_gaps=("fund_nav_watchlist_only",),
    ),
    "trading_calendar": _schema(
        [
            ("date", _DATE),
            ("is_open", _BOOL),
            ("source", _STR),
            ("updated_at", pl.Datetime("us")),
        ],
        partitioning="single",
        primary_key=("date",),
        write_semantics="merge",
        layer="reference",
        owner="trading_calendar",
        point_in_time="reference",
    ),
    "regime_history": _schema(
        [
            ("date", _DATE),
            ("state", _STR),
            ("score", _I64),
            ("limit_up", _I64),
            ("limit_down", _I64),
            ("broken_limit", _I64),
            ("max_consecutive", _I64),
            ("seal_rate", _F64),
            ("up_count", _I64),
            ("down_count", _I64),
            ("up_ratio", _F64),
            ("index_pct", _F64),
            ("above_ma20_pct", _F64),
            ("total_amount", _F64),
            ("avg_turnover", _F64),
            ("avg_pct", _F64),
            ("median_pct", _F64),
            ("strong_up_pct", _F64),
            ("strong_down_pct", _F64),
            ("profit_score", _I64),
            ("speculation_score", _I64),
            ("resilience_score", _I64),
            ("trend_score", _I64),
            ("first_board", _I64),
            ("ge2_count", _I64),
            ("ge3_count", _I64),
            ("ge5_count", _I64),
            ("ladder_completeness", _F64),
            ("promo_pool", _I64),
            ("promo_rate", _F64),
            ("phase", _STR),
        ],
        partitioning="single",
        primary_key=("date",),
        write_semantics="merge",
        owner="regime_pipeline",
        point_in_time="final_only",
    ),
    "mainline_history": _schema(
        [
            ("date", _DATE),
            ("kind", _STR),
            ("member", _STR),
            ("limit_up_count", _U32),
            ("ge2_count", _U32),
            ("max_boards", _U32),
            ("boards_sum", _U32),
            ("rungs_filled", _U32),
            ("leader_symbol", _STR),
            ("score", _F64),
            ("rank", _U32),
        ],
        partitioning="single",
        primary_key=("date", "kind", "member"),
        write_semantics="merge",
        owner="mainline_pipeline",
        point_in_time="final_only",
    ),
}


# ---------------------------------------------------------------------------
# live 分层: 盘中数据只写这些表，盘后 canonical 只由 owner 发布。
# 列与 canonical 严格对齐，读侧可直接 union / 覆盖；表名固定为 `<canonical>_live`。
# ---------------------------------------------------------------------------

LIVE_TABLE_FOR: dict[str, str] = {
    "kline_daily_live": "kline_daily",
    "kline_etf_daily_live": "kline_etf_daily",
    "kline_index_daily_live": "kline_index_daily",
    "kline_minute_live": "kline_minute",
    "kline_etf_minute_live": "kline_etf_minute",
    "kline_daily_enriched_live": "kline_daily_enriched",
    "kline_etf_enriched_live": "kline_etf_enriched",
    "kline_index_enriched_live": "kline_index_enriched",
}

_LIVE_OWNERS = {
    "kline_daily_live": "realtime_quote",
    "kline_etf_daily_live": "intraday_persist",
    "kline_index_daily_live": "realtime_quote",
    "kline_minute_live": "intraday_persist",
    "kline_etf_minute_live": "intraday_persist",
    "kline_daily_enriched_live": "realtime_quote",
    "kline_etf_enriched_live": "realtime_quote",
    "kline_index_enriched_live": "realtime_quote",
}

for _live_name, _canonical_name in LIVE_TABLE_FOR.items():
    _canonical = TABLES[_canonical_name]
    TABLES[_live_name] = _schema(
        list(_canonical.columns),
        partitioning=_canonical.partitioning,
        primary_key=_canonical.primary_key,
        write_semantics="merge",
        coverage_family=_canonical.coverage_family,
        allowed_extra=_canonical.allowed_extra,
        layer="live",
        owner=_LIVE_OWNERS[_live_name],
        point_in_time="intraday_provisional",
        coverage_denominator=_canonical.coverage_denominator,
        canonical_table=_canonical_name,
    )


def canonical_tables() -> tuple[str, ...]:
    """所有 canonical 物理表（不含衍生 live 表）。"""
    return tuple(name for name, schema in TABLES.items() if schema.layer == "canonical")


def live_tables() -> tuple[str, ...]:
    return tuple(name for name, schema in TABLES.items() if schema.layer == "live")


def is_canonical(table: str) -> bool:
    schema = TABLES.get(table)
    return bool(schema and schema.layer == "canonical")


def canonical_for(table: str) -> str | None:
    """live 表返回对应 canonical；canonical 原样返回；未登记返回 None。"""
    schema = TABLES.get(table)
    if schema is None:
        return None
    if schema.layer == "live":
        return schema.canonical_table
    return table


def owner_of(table: str) -> str | None:
    schema = TABLES.get(table)
    return schema.owner if schema else None


def get_schema(table: str) -> TableSchema:
    """返回表契约；未登记表抛 KeyError，调用方应显式决定是否忽略。"""
    return TABLES[table]


def normalize_frame(
    table: str,
    frame: pl.DataFrame,
    *,
    drop_extra: bool = False,
) -> pl.DataFrame:
    """把新写入帧补齐到契约列并放到规范顺序。

    默认保留额外列（例如 repair_source），避免把修复审计信息静默丢掉；严格写路径
    可传 `drop_extra=True`。缺列补 null，已有列按契约类型做非严格 cast。
    """
    schema = get_schema(table)
    # 空帧不能用 lit(None) 补列：那会凭空造出一行。审计/测试会把空输入当
    # “没有数据”处理，因此这里必须保留 0 行，只生成契约 schema。
    if frame.is_empty():
        out = pl.DataFrame(
            {name: pl.Series(name, [], dtype=dtype) for name, dtype in schema.columns}
        )
        if not drop_extra:
            extras = [name for name in frame.columns if name not in schema.names]
            if extras:
                out = pl.concat(
                    [out, frame.select(extras).clear()],
                    how="horizontal",
                )
        return out.select(
            [*schema.names, *[name for name in out.columns if name not in schema.names]]
        )

    out = frame
    for name, dtype in schema.columns:
        if name not in out.columns:
            out = out.with_columns(pl.lit(None, dtype=dtype).alias(name))
        else:
            out = out.with_columns(pl.col(name).cast(dtype, strict=False).alias(name))

    ordered = list(schema.names)
    if not drop_extra:
        ordered.extend(name for name in out.columns if name not in schema.names)
    return out.select(ordered)


def schema_missing(table: str, frame: pl.DataFrame) -> tuple[str, ...]:
    """返回契约中有、帧中缺的列。"""
    return tuple(name for name in get_schema(table).names if name not in frame.columns)


def schema_extra(table: str, frame: pl.DataFrame) -> tuple[str, ...]:
    """返回帧中不在契约列里的额外列。"""
    expected = set(get_schema(table).names)
    return tuple(name for name in frame.columns if name not in expected)


def column_order_ok(table: str, frame: pl.DataFrame) -> bool:
    """契约列是否按规范顺序出现在帧的前缀。额外列只允许出现在末尾。"""
    names = list(frame.columns)
    expected = list(get_schema(table).names)
    return names[: len(expected)] == expected


def schema_signature(frame: pl.DataFrame) -> tuple[str, ...]:
    """用于审计的轻量签名：列名 + 类型。"""
    return tuple(f"{name}:{dtype}" for name, dtype in frame.schema.items())
