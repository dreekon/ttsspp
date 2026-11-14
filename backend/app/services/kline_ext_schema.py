"""`kline_daily_ext` / `kline_etf_daily_ext` 的落盘契约与写分区原语。

为什么单独一个模块
------------------
这两张表原本由 LGDB 逐标的回补工具（2026-11-13 删除）独占写入，
2026-11-13 起改由 `axdata_daily_ext`（按日查 AxData `daily` 宽表）写入，
LGDB 工具随之删除。表契约不能跟着写入方一起消失，故把「列定义 / 股票-ETF
分流 / 读维表 / 写分区」抽到这里 —— **逐字搬运，口径零漂移**。

`write_partition` 的 canonical owner 仍是 `lgdb_ext_backfill`
--------------------------------------------------------------
`assert_canonical_write_path(..., "lgdb_ext_backfill")` 里的名字是这两张表的
canonical owner（`schema_registry` / `data_catalog` 同此），不是「谁在写」的
记录。改 owner 会让所有历史修复脚本（`scripts/ops/backfill_ext_ref_close.py`
等）一起被守卫拒绝，收益为零，故保持不变。
"""
from __future__ import annotations

import logging
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

TABLE = "kline_daily_ext"          # 股票（与 kline_daily 对齐）
ETF_TABLE = "kline_etf_daily_ext"  # ETF（与 kline_etf_daily 对齐）

SCHEMA = {
    "symbol": pl.Utf8,        # 与 kline_daily.symbol 完全一致 (000001.SZ)
    "date": pl.Date,          # 与 kline_daily.date 一致
    "pre_close": pl.Float64,  # 昨收(元)
    "ref_close": pl.Float64,  # 交易所除权参考价(= pct_chg 分母; 股票由 close/pct_chg 计算)
    "turnover": pl.Float64,   # 换手率(%)
    "pct_chg": pl.Float64,    # 涨跌幅(%)
    "amplitude": pl.Float64,  # 振幅(%)
    "is_st": pl.Boolean,      # 是否 ST
    "vol_ratio": pl.Float64,  # 量比
    "total_share": pl.Int64,  # 总股本(股)
    "float_share": pl.Int64,  # 流通股本(股)
    "total_mv": pl.Int64,     # 总市值(元)
    "float_mv": pl.Int64,     # 流通市值(元)
    "pe_ttm": pl.Float64,     # 市盈率TTM
    "pb": pl.Float64,         # 市净率
    "volume_hand": pl.Float64,  # = LGDB volume/100，与 kline_daily.volume 同口径
    "source": pl.Utf8,        # 来源标记 lgdb
}


def load_symbol_sets(data_dir: Path) -> tuple[set[str], set[str]]:
    """读 TSP 股票/ETF 的权威 symbol 集合，用于把 LGDB 的记录分流。

    LGDB 的 `日k` 表把股票、ETF、LOF 混在一起（同一天 7584 条里，
    股票仅 ~5567），必须按 TSP 维表归类，不能凭代码段猜。

    2026-11-06: 之前用 `kline_daily` 历史并集当股票域，导致曾出现在股票表里的
    LOF 被永久判成股票，扩展行持续写进 `kline_daily_ext`。现改为维表优先：
    `instruments_etf` 是 ETF 权威，`instruments` 是股票权威，两者重叠时以 ETF
    为准（与 `resolve_asset_type` 的判定顺序一致）。维表缺失时才退回历史并集。
    """

    def _dimension_symbols(name: str) -> set[str]:
        base = data_dir / name
        for path in (base / f"{name}.parquet", base / "part.parquet"):
            if not path.exists():
                continue
            try:
                return set(
                    pl.read_parquet(path, columns=["symbol"])["symbol"]
                    .cast(pl.Utf8)
                    .to_list()
                )
            except Exception as exc:  # noqa: BLE001 — 维表坏时退回历史并集
                logger.warning("读取维表 %s 失败, 退回历史日K并集: %s", path, exc)
        return set()

    def _historical_symbols(sub: str) -> set[str]:
        root = data_dir / sub
        out: set[str] = set()
        if not root.is_dir():
            return out
        for part in root.glob("date=*/part.parquet"):
            try:
                out.update(
                    pl.read_parquet(part, columns=["symbol"])["symbol"].to_list()
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    stocks = _dimension_symbols("instruments")
    etfs = _dimension_symbols("instruments_etf")
    if stocks and etfs:
        return stocks - etfs, etfs

    logger.warning("股票/ETF 维表不完整, 分类退回历史日K并集")
    stocks = stocks or _historical_symbols("kline_daily")
    etfs = etfs or _historical_symbols("kline_etf_daily")
    return stocks - etfs, etfs


def classify(symbol: str, stocks: set[str], etfs: set[str]) -> str:
    """返回 'stock' / 'etf'。

    2026-10-23: 原来还有第三类 'fund'（LOF/封闭基金 → kline_fund_daily_ext）。
    该表已废弃 —— LOF 并入 instruments_etf 后, 主体日K 在 kline_etf_daily,
    扩展字段也随之统一到 kline_etf_daily_ext。故 'fund' 类现在并入 'etf'。
    """
    if symbol in etfs:
        return "etf"
    if symbol in stocks:
        return "stock"
    # 维表都没有的基金/退市品种统一进 ETF 扩展表，避免再次污染股票 ext。
    return "etf"


def write_partition(df: pl.DataFrame, out_dir: Path, d: str) -> int:
    """写 date=YYYY-MM-DD/part.parquet；已存在则合并并按 (symbol,date) 去重。"""
    part = out_dir / f"date={d}"
    part.mkdir(parents=True, exist_ok=True)
    target = part / "part.parquet"
    df = df.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))

    def _normalize(frame: pl.DataFrame) -> pl.DataFrame:
        """强制列集合与顺序对齐 SCHEMA，缺失列补 null。"""
        for col, dtype in SCHEMA.items():
            if col not in frame.columns:
                frame = frame.with_columns(pl.lit(None, dtype=dtype).alias(col))
        frame = frame.select(list(SCHEMA.keys()))
        return frame.cast(SCHEMA)

    # ETF ext 的 pre_close 本身就是除权参考价（股票 ext 才是原始昨收）；
    # 用 pre_close 覆盖 close/pct_chg 反推值，避免 2 位小数涨跌幅的量化噪声。
    if out_dir.name == ETF_TABLE and "pre_close" in df.columns:
        if "ref_close" not in df.columns:
            df = df.with_columns(pl.lit(None, dtype=pl.Float64).alias("ref_close"))
        df = df.with_columns(
            pl.coalesce([pl.col("pre_close"), pl.col("ref_close")]).alias("ref_close")
        )
    df = _normalize(df)
    if target.exists():
        old = _normalize(pl.read_parquet(target))
        df = pl.concat([old, df], how="vertical_relaxed")
    df = df.unique(subset=["symbol", "date"], keep="last")
    df = df.sort("symbol")
    from app.tickflow.repository import assert_canonical_write_path

    assert_canonical_write_path(target, "lgdb_ext_backfill")
    df.write_parquet(target)
    return df.height
