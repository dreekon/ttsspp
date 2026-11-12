"""交易所除权参考价与「昨收」的两种口径。

**A 股有两个都叫「昨收」的量，混用会让涨跌停价与涨跌幅同时错。**

1. **原始昨收**（`pre_close`）：上一交易日实际成交的收盘价，未做除权调整。
   `kline_daily_ext.pre_close`（股票）存的是这个。
2. **交易所除权参考价**（`ref_close`）：`pct_chg` 的**分母**，除权日被交易所
   按分红送配调整过。`kline_daily_enriched` 算涨跌停价用的是它。

两者只在非除权日相等；除权日相差可达 28pp（实测 `688610.SH` 2026-10-19：
原始昨收 113.00、参考价 80.57、`pct_chg=-1.69`）。所以：

* 算涨跌幅 → 直接用源端 `pct_chg` 列，**不要**用 `close/pre_close-1`；
* 算涨跌停价 → 用 `exchange_ref_close()`（或 enriched 的 `raw_close` 序列）；
* 校验 → `exchange_ref_close(close, pct_chg)` 应等于 `adj.prev_close / adj.ex_factor`。

**ETF 的 `pre_close` 是反例**：`kline_etf_daily_ext.pre_close` 存的**就是**
除权参考价（ETF 分红折算后交易所给的理论昨收），所以 ETF 侧 `ref_close = pre_close`，
不能再用 `close/(1+pct_chg)` 反推（ETF 面值小、`pct_chg` 只有 2 位小数，
反推出来的 0.1%~0.5% 全是价格取整噪声）。同名列两种语义 —— 这是 schema registry
登记列语义的直接动因。
"""

from __future__ import annotations

import math

import numpy as np
import polars as pl


def exchange_ref_close(close: float, pct_chg: float) -> float | None:
    """交易所除权参考价 = `close / (1 + pct_chg/100)`。

    返回 `None` 表示入参不可信（非有限数、`close <= 0`、`pct_chg <= -100`）——
    宁可「不可计算」也不要伪造一个数。
    """
    if close is None or pct_chg is None:
        return None
    c = float(close)
    p = float(pct_chg)
    if not np.isfinite(c) or not np.isfinite(p) or c <= 0:
        return None
    denom = 1.0 + p / 100.0
    if denom <= 0:
        return None
    return c / denom


def polars_exchange_ref_close(close: pl.Expr, pct_chg: pl.Expr) -> pl.Expr:
    """向量化 :func:`exchange_ref_close`；口径完全一致。"""
    denom = 1.0 + pct_chg.cast(pl.Float64) / 100.0
    return (
        pl.when((close > 0) & denom.is_finite() & (denom > 0))
        .then(close.cast(pl.Float64) / denom)
        .otherwise(None)
    )


def ex_rights_ref_price(
    prev_close: float,
    dividend: float,
    bonus: float,
    allot: float,
    allot_price: float,
) -> float | None:
    """除权除息参考价 = `(P - D + AR·AP) / (1 + S + AR)`，half-up 保留 2 位。

    参数均为**每股**口径（`dividend` 每股派息、`bonus` 每股送转、`allot` 每股配股、
    `allot_price` 配股价）。源端若按「每 10 股」给，调用方先除以 10。

    half-up 是交易所口径；银行家舍入会让约半数事件在第 2 位小数上偏离
    （与既有因子表对拍实证）。**参考价先舍入、再算因子**，顺序不可反 ——
    这正是 41,120 条逐位一致的原因。
    """
    denom = 1.0 + bonus + allot
    if denom <= 0:
        return None
    value = (prev_close - dividend + allot * allot_price) / denom
    return math.floor(value * 100 + 0.5) / 100


def add_ref_close(
    frame: pl.DataFrame,
    *,
    close: str = "close",
    pct_chg: str = "pct_chg",
    pre_close: str = "pre_close",
) -> pl.DataFrame:
    """补 `ref_close` 列（交易所除权参考价），供读侧统一口径。

    优先级：

    1. 已有 `ref_close` → 原样返回（不覆盖别人的计算结果）；
    2. 有 `close` + `pct_chg` → 按 `pct_chg` 分母反推（股票 ext 的权威口径）；
    3. 只有 `pre_close` → 用它兜底（ETF ext 的 `pre_close` 本身就是参考价）；
    4. 都没有 → 补 null 列，明确「不可计算」而不是伪造。
    """
    if "ref_close" in frame.columns:
        return frame
    if close in frame.columns and pct_chg in frame.columns:
        return frame.with_columns(
            polars_exchange_ref_close(pl.col(close), pl.col(pct_chg)).alias("ref_close")
        )
    if pre_close in frame.columns:
        return frame.with_columns(
            pl.col(pre_close).cast(pl.Float64, strict=False).alias("ref_close")
        )
    return frame.with_columns(pl.lit(None, dtype=pl.Float64).alias("ref_close"))


__all__ = [
    "add_ref_close",
    "ex_rights_ref_price",
    "exchange_ref_close",
    "polars_exchange_ref_close",
]
