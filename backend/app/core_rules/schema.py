"""各表的 canonical 列清单与 dtype —— **唯一权威**。

「canonical」在这里指落盘契约：`data/<table>/date=*/part.parquet` 的列名、列序、
dtype。读侧按列名取数，写侧按这份清单裁剪，两边同源才不会出现
「写 8 列、读 9 列，多出来那列恒为 null」。

为什么区分 `*_COLS` 与 `*_PROVIDER_COLS`
========================================
同一个表在**落盘**与**provider 出参**两个边界上的列集不同，且这个差异是
语义性的，不是遗漏：

* 日K：落盘多 `quote_ts`（行情时间戳，用于盘后校验/量比折算），provider 层
  不带（历史日K没有行情时刻，多一列会被 `_persist_daily_chunks` 原样写进分区）。
* 分钟K：落盘多 `source`（「这一行由哪条链路写入」的唯一凭据，健康检查判缺口
  靠它），provider 层**也**应当带 —— 因为 provider 自己就知道 `source`
  （`mapping.minute_from_rows(..., source=...)`）。此前 8 列的写法导致
  落盘层补 null、`intraday_persist` 再手工补一次，是 `source` 恒为 null 的根因。

因此：`MINUTE_PROVIDER_COLS` 只用于「上游帧没有 source、由归一函数落列」的
通用边界（TickFlow 等）；AxData 这类自己知道来源的 provider 直接用 `MINUTE_COLS`。
"""

from __future__ import annotations

import polars as pl

# ================================================================
# 日K
# ================================================================
# 落盘契约（kline_daily / kline_daily_ext 的公共前 8 列 + quote_ts）
DAILY_COLS: tuple[str, ...] = (
    "symbol", "date", "open", "high", "low", "close", "volume", "amount", "quote_ts",
)

# provider 出参（不含 quote_ts，理由见模块 docstring）
DAILY_PROVIDER_COLS: tuple[str, ...] = DAILY_COLS[:-1]

# enriched 存储列：前复权价 + 不复权原始价 + 依赖历史状态的递推列
ENRICHED_STORAGE_COLS: tuple[str, ...] = (
    "symbol", "date",
    "open", "high", "low", "close",          # 前复权
    "volume", "amount",
    "raw_close", "raw_high", "raw_low",      # 不复权原始价
    "turnover_rate",                          # 依赖当时的 float_shares, 不可回推
    "consecutive_limit_ups",                  # 递推状态, 需从历史 cum_sum
    "consecutive_limit_downs",
    "quote_ts",
)

# ================================================================
# 分钟K
# ================================================================
# 落盘契约。必须含 `source`：缺口判据与来源追溯都看它。
MINUTE_COLS: tuple[str, ...] = (
    "symbol", "datetime", "open", "high", "low", "close", "volume", "amount", "source",
)

# 通用 provider 边界：上游帧可能没有 source，由归一函数按入参落成实体列
MINUTE_PROVIDER_COLS: tuple[str, ...] = tuple(c for c in MINUTE_COLS if c != "source")

# ================================================================
# dtype
# ================================================================
# 空帧必须按这份 schema 构造，否则「无数据的窗口」会悄悄产生 dtype 漂移，
# 落盘后与其它分区拼不起来（`pl.concat` 按位置对齐，宽度一致但类型不一致会抛）。
_DAILY_DTYPES: dict[str, type[pl.DataType]] = {
    "symbol": pl.String,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "quote_ts": pl.Int64,
}

_MINUTE_DTYPES: dict[str, type[pl.DataType]] = {
    "symbol": pl.String,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
    "source": pl.String,
}


def daily_schema() -> dict[str, type[pl.DataType]]:
    """`DAILY_COLS` 的 dtype（含 `quote_ts`）。"""
    return dict(_DAILY_DTYPES)


def daily_provider_schema() -> dict[str, type[pl.DataType]]:
    """`DAILY_PROVIDER_COLS` 的 dtype（不含 `quote_ts`）。"""
    return {c: _DAILY_DTYPES[c] for c in DAILY_PROVIDER_COLS}


def minute_schema() -> dict[str, type[pl.DataType]]:
    """`MINUTE_COLS` 的 dtype（含 `source`）。"""
    return dict(_MINUTE_DTYPES)


def minute_provider_schema() -> dict[str, type[pl.DataType]]:
    """`MINUTE_PROVIDER_COLS` 的 dtype（不含 `source`）。"""
    return {c: _MINUTE_DTYPES[c] for c in MINUTE_PROVIDER_COLS}


# ================================================================
# 财务表
# ================================================================
# 财务表是**宽表 + 透传**：已知字段按 canonical 改名，未知指标按原名透传
# （`mapping.METRICS_FIELD_MAP.get(index_id, index_id)`）。因此这里给的是
# **必需列**而不是精确列清单 —— 多出来的透传列合法，缺了必需列才是缺陷。
FUNDAMENTAL_KEY_COLS: tuple[str, ...] = ("symbol", "period_end", "announce_date")

FUNDAMENTAL_TABLES: tuple[str, ...] = (
    "metrics", "income", "balance_sheet", "cash_flow", "shares",
)

FUNDAMENTAL_REQUIRED_COLS: dict[str, tuple[str, ...]] = {
    "metrics": FUNDAMENTAL_KEY_COLS + (
        # 回测 `FUNDAMENTAL_FACTORS` 直接消费的 7 个因子列（bps 见 pb_latest）
        "eps_basic", "bps", "roe", "gross_margin", "net_margin",
        "revenue_yoy", "net_income_yoy", "debt_to_asset_ratio",
    ),
    "income": FUNDAMENTAL_KEY_COLS + (
        "revenue", "operating_cost", "selling_expense", "admin_expense",
        "rd_expense", "operating_profit", "total_profit", "income_tax",
        "net_income", "net_income_attributable", "basic_eps", "fiscal_year",
    ),
    "balance_sheet": FUNDAMENTAL_KEY_COLS + (
        "total_assets", "total_current_assets", "total_non_current_assets",
        "cash_and_equivalents", "accounts_receivable", "total_liabilities",
        "total_equity", "fiscal_year",
    ),
    "cash_flow": FUNDAMENTAL_KEY_COLS + (
        "net_operating_cash_flow", "net_investing_cash_flow",
        "net_financing_cash_flow", "capex", "net_cash_change", "fiscal_year",
    ),
    # shares 无固定列：随源端股本字段变化，只要求能按 (symbol, 报告期) 对齐。
    "shares": FUNDAMENTAL_KEY_COLS,
}

# ================================================================
# 其它小表（维度/因子）
# ================================================================
INSTRUMENT_COLS: tuple[str, ...] = (
    "symbol", "name", "code", "exchange", "asset_type", "source",
)

# 因子表：**键列**是硬契约，其余是可选列。
# 实测两表不同形：`adj_factor/all.parquet`（股票，57,944 行）没有 `source`，
# `adj_factor_etf/all.parquet`（303 行）有 —— 因为 ETF 侧由反推脚本写入，
# 需要来源标记参与去重信任序。所以这里不能给精确列清单。
ADJ_FACTOR_KEY_COLS: tuple[str, ...] = ("symbol", "trade_date", "ex_factor")
ADJ_FACTOR_EVENT_COLS: tuple[str, ...] = (
    "symbol", "trade_date", "ex_factor",
    "dividend", "bonus", "allot", "allot_price", "prev_close",
)

__all__ = [
    "ADJ_FACTOR_EVENT_COLS",
    "ADJ_FACTOR_KEY_COLS",
    "DAILY_COLS",
    "DAILY_PROVIDER_COLS",
    "ENRICHED_STORAGE_COLS",
    "FUNDAMENTAL_KEY_COLS",
    "FUNDAMENTAL_REQUIRED_COLS",
    "FUNDAMENTAL_TABLES",
    "INSTRUMENT_COLS",
    "MINUTE_COLS",
    "MINUTE_PROVIDER_COLS",
    "daily_provider_schema",
    "daily_schema",
    "minute_provider_schema",
    "minute_schema",
]
