"""AxData `daily` → TSP `kline_daily_ext` / `kline_etf_daily_ext`。

为什么单独一个模块
------------------
`kline_daily_ext` 原先由 LGDB 逐标的回补工具（2026-11-13 删除）打
`日k:{code}:{ymd}` 取扩展字段，一个交易日 ≈ 7.6k 次请求。AxData 侧 `daily`
已经把这些列落成宽表，一次按日窗口查询就能拿全，所以停 LGDB 后需要一条
**同形状、同口径**的写入路径（表契约与写分区原语见 `kline_ext_schema`）。

口径对齐（2026-11-09 实测，13 个数值列逐字段 0 差异）
----------------------------------------------------
| 列 | 来源 | 说明 |
| --- | --- | --- |
| `pre_close` | `daily.pre_close` | AxData 这里就是**原始昨收**，与 TSP ext 同义 |
| `ref_close` | `daily.ref_close` | 交易所除权参考价（`pct_chg` 分母） |
| `volume_hand` | `round(daily.vol, 0)` | `vol` 已是手；LGDB 侧是 `round(股/100)`，两者同形 |
| 其余数值列 | 同名透传 | 单位一致（金额=元、比例=百分数） |
| `source` | `axdata:<row source>` | 保留行级来源，便于混合源追溯 |

ETF 的 `pb` 特殊：LGDB 历史分区把「无估值」写成 `0.0` 占位，而不是 null。
AxData 的 `daily` 对 ETF 也可能给 null（新快照）或 `0.0`（旧行）。这里统一
归成 `0.0`，让切换写入方不改变分区语义。

写入纪律
--------
只写 canonical 表，且走 `assert_canonical_write_path(..., "lgdb_ext_backfill")`。
这不是「假装还是 LGDB」，而是这两张 ext 表的 canonical owner 就叫这个名字；
改 owner 会让所有历史修复脚本一起失效，收益为零。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path

import polars as pl

from app.plugins.axdata.client import AxDataClient
from app.plugins.axdata.mapping import date_to_vendor, to_date, to_symbol
from app.services.kline_ext_schema import (
    ETF_TABLE,
    SCHEMA,
    TABLE,
    classify,
    load_symbol_sets,
    write_partition,
)

logger = logging.getLogger(__name__)

# AxData `daily` 里与 ext 同形的列；`ts_code`/`trade_date` 单独处理。
EXT_SOURCE_COLUMNS: tuple[str, ...] = (
    "pre_close",
    "ref_close",
    "turnover",
    "pct_chg",
    "amplitude",
    "is_st",
    "vol_ratio",
    "total_share",
    "float_share",
    "total_mv",
    "float_mv",
    "pe_ttm",
    "pb",
)
QUERY_FIELDS: tuple[str, ...] = (
    "ts_code",
    "trade_date",
    "close",
    "vol",
    "source",
    *EXT_SOURCE_COLUMNS,
)
INT_COLUMNS = ("total_share", "float_share", "total_mv", "float_mv")


def _empty() -> pl.DataFrame:
    return pl.DataFrame({name: pl.Series(name, [], dtype=dtype) for name, dtype in SCHEMA.items()})


def _normalize(frame: pl.DataFrame) -> pl.DataFrame:
    """补齐契约列并强制类型；缺列补 null（与 lgdb 写入方同形）。"""
    for column, dtype in SCHEMA.items():
        if column not in frame.columns:
            frame = frame.with_columns(pl.lit(None, dtype=dtype).alias(column))
    return frame.select(list(SCHEMA)).cast(SCHEMA)


def rows_to_ext(rows: list[dict]) -> pl.DataFrame:
    """AxData 原始行 → ext 契约帧（尚未按股票/ETF 分流）。"""
    if not rows:
        return _empty()

    raw = pl.DataFrame(
        {name: [row.get(name) for row in rows] for name in QUERY_FIELDS},
        infer_schema_length=None,
    )
    # 代码/日期归一只对去重后的键做，再映射回全表：与逐行 to_symbol/to_date
    # 完全等价，但一天 7.6k 行只调用 7.6k 次而不是 2 倍。
    codes = [code for code in raw["ts_code"].unique().to_list() if code is not None]
    symbol_map = {code: to_symbol(code) for code in codes}
    days = [day for day in raw["trade_date"].unique().to_list() if day is not None]
    date_map = {day: to_date(day) for day in days}
    frame = raw.with_columns(
        pl.col("ts_code").replace_strict(symbol_map, default=None).alias("symbol"),
        pl.col("trade_date").replace_strict(date_map, default=None).alias("date"),
        pl.col("vol").cast(pl.Float64, strict=False).round(0).alias("volume_hand"),
        pl.col("source").cast(pl.String, strict=False).fill_null("unknown").alias("source"),
    )
    for column in INT_COLUMNS:
        frame = frame.with_columns(pl.col(column).cast(pl.Float64, strict=False).round(0).cast(pl.Int64))
    frame = frame.with_columns(
        pl.concat_str([pl.lit("axdata:"), pl.col("source")]).alias("source")
    )
    total = frame.height
    # AxData `daily` 会混入「只有 fuyao 估值、没有 OHLCV」的行（实测 2026-11-10
    # 有 7 只）。它们不在 `kline_daily` 里，写进 ext 会让两表键不再重合，
    # 下游 LEFT JOIN 时表现为「有估值没有K线」的幽灵行。ext 是日K的侧表，
    # 只保留有收盘价且有成交量的行。
    frame = frame.filter(
        pl.col("symbol").is_not_null()
        & pl.col("date").is_not_null()
        & pl.col("close").is_not_null()
        & pl.col("vol").is_not_null()
    )
    if frame.height != total:
        logger.warning(
            "axdata ext: %d 行缺代码/日期或无 OHLCV 已丢弃 (共 %d 行)", total - frame.height, total
        )
    if frame.is_empty():
        return _empty()
    return _normalize(frame)


def fetch_day_rows(client: AxDataClient, day: date) -> list[dict]:
    """取某交易日的 `daily` 宽表行。分页由 client 负责切窗，不会静默截断。"""
    vendor_day = date_to_vendor(day)
    rows: list[dict] = []
    for page in client.query_paged(
        "daily",
        fields=list(QUERY_FIELDS),
        start_date=vendor_day,
        end_date=vendor_day,
    ):
        rows.extend(page)
    return rows


def export_day(
    day: date,
    *,
    data_dir: Path,
    client: AxDataClient | None = None,
) -> dict[str, int]:
    """把一天的 AxData `daily` 写成两张 ext 分区。返回 {stock, etf} 行数。"""
    own_client = client is None
    client = client or AxDataClient()
    try:
        rows = fetch_day_rows(client, day)
    finally:
        if own_client:
            client.close()

    if not rows:
        logger.warning("axdata ext %s: AxData daily 无当日行，未写入任何分区", day)
        return {"stock": 0, "etf": 0}

    stocks, etfs = load_symbol_sets(data_dir)
    # 两张维表都读不到时 `classify()` 会把所有标的兜底判成 etf —— 那会把整市场
    # 股票写进 `kline_etf_daily_ext`，且是**静默**污染（分区看起来正常）。维表是
    # 每日同步的，偶发缺失完全可能，因此这里宁可整日不写也不猜。
    if not stocks and not etfs:
        logger.warning(
            "axdata ext %s: instruments / instruments_etf 维表均为空，"
            "无法区分股票与 ETF，拒绝写入（避免整市场股票落进 ETF ext）",
            day.isoformat(),
        )
        return {"stock": 0, "etf": 0}

    frame = rows_to_ext(rows)
    if frame.is_empty():
        return {"stock": 0, "etf": 0}

    day_text = day.isoformat()
    written = {"stock": 0, "etf": 0}
    symbols = frame["symbol"].unique().to_list()
    kind_map = {symbol: classify(symbol, stocks, etfs) for symbol in symbols}
    kinds = frame.with_columns(
        pl.col("symbol").replace_strict(kind_map, default="etf").alias("kind")
    )
    for kind, table in (("stock", TABLE), ("etf", ETF_TABLE)):
        sub = kinds.filter(pl.col("kind") == kind).drop("kind")
        if sub.is_empty():
            continue
        if kind == "etf":
            # ETF 分区的 pb 占位规则与股票不同，单独归一次。
            sub = sub.with_columns(pl.col("pb").fill_null(0.0))
        # write_partition 的入参 date 是字符串；分区目录名由它拼。
        sub = sub.with_columns(pl.col("date").dt.strftime("%Y-%m-%d"))
        written[kind] = write_partition(sub, data_dir / table, day_text)
    logger.info("axdata ext %s: 写入 %s", day_text, written)
    return written
