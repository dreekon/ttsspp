"""涨跌停规则：幅度表、上市初期无涨跌幅窗口、涨跌停价取整。

本模块是从 `app/price_limits.py` **迁入的纯规则部分**（不含 numpy 矩阵构建，
那部分留在原处）。两者的关系是「同一份口径的两个门面」：

* 新代码、插件、运维脚本 → 从这里 import（不牵进 `indicators.pipeline`）；
* 上游 `app/price_limits.py` 保持原样，由 `tests/test_contract_core_rules.py`
  守护它与本模块逐值一致。

为什么不能只留一份：`app/price_limits.py` 是**上游文件**，删/改它都会在升级时
产生冲突（§6 硬约束）。而插件又不能 import 它 —— 它没有 `app.*` 依赖问题，
但会让人误以为插件可以依赖指标管道。所以规则下沉到这里，上游文件不动。

幅度表
======
| 板块 | 判据 | 幅度 |
| --- | --- | --- |
| 北交所 | 后缀 `.BJ` | ±30% |
| 创业板 | 前缀 300/301/302 | ±20%（2020-08-24 前 ±10%） |
| 科创板 | 前缀 688/689 | ±20% |
| 主板 | 其余 | ±10%（主板 ST 2026-07-06 前 ±5%） |

**判据必须是后缀 `.BJ`，不能是「裸码以 8/4/92 开头」**：`920xxx` 段在源端
会被错标成 `.SH`，靠裸码判断会把北交所股票当成主板。实测 instruments 里
「裸码以 8/4/92 开头但不是 `.BJ`」的标的是 0 只，两种写法当前等价 —— 但
等价是**今天的巧合**，不是契约；后缀判据在新股上市时不会失效。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta

import numpy as np
import polars as pl

# ================================================================
# 常量
# ================================================================
MAIN_BOARD_LIMIT = 0.10
LEGACY_MAIN_BOARD_ST_LIMIT = 0.05
GROWTH_BOARD_LIMIT = 0.20
BEIJING_BOARD_LIMIT = 0.30

# 创业板注册制改革首日: 此前创业板与主板同为 ±10% (风险警示股 ±5%), 当日起 ±20%。
GEM_20PCT_LIMIT_START_DATE = date(2020, 8, 24)
# 主板风险警示股 ±5% → ±10% 的生效日
MAIN_BOARD_ST_LIMIT_CHANGE_DATE = date(2026, 7, 6)

# 注册制新股「无涨跌幅限制」窗口的板块起点
MAIN_BOARD_REGISTRATION_DATE = date(2023, 2, 17)
GEM_REGISTRATION_DATE = date(2020, 8, 24)
STAR_REGISTRATION_DATE = date(2019, 7, 22)
BJ_OPENING_DATE = date(2021, 11, 15)

NO_LIMIT_WINDOW_TRADING_DAYS = 5      # 沪深主板/创业板/科创板
NO_LIMIT_WINDOW_TRADING_DAYS_BJ = 1   # 北交所仅上市首日

# 无交易日历可用时的保守日历天边际: 5 个交易日最坏跨 ~15 个日历天
# (含国庆中秋连休), 1 个交易日跨 3 天。近似路径宁多标勿漏标 —— 窗口外
# 多标的后果是漏一个涨停标记, 把无涨跌幅日误判成涨停的代价高得多。
NO_LIMIT_CALENDAR_MARGIN_DAYS = 15
NO_LIMIT_CALENDAR_MARGIN_DAYS_BJ = 3

_GEM_PREFIXES = ("300", "301", "302")
_STAR_PREFIXES = ("688", "689")


# ================================================================
# 板块判定
# ================================================================
def is_beijing(symbol: str) -> bool:
    return str(symbol).endswith(".BJ")


def is_gem(symbol: str) -> bool:
    """创业板（含注册制前的 300 段）。北交所不算。"""
    return not is_beijing(symbol) and str(symbol).startswith(_GEM_PREFIXES)


def is_star(symbol: str) -> bool:
    return str(symbol).startswith(_STAR_PREFIXES)


def board_limit_pct(symbol: str) -> float:
    """板块基准幅度（不含 ST、不含注册制前的创业板回退）。"""
    if is_beijing(symbol):
        return BEIJING_BOARD_LIMIT
    if is_gem(symbol) or is_star(symbol):
        return GROWTH_BOARD_LIMIT
    return MAIN_BOARD_LIMIT


def is_risk_warning_name(name: str | None) -> bool:
    """名称是否含风险警示标记（`ST` / `*ST`）。"""
    return "ST" in str(name or "").upper()


def price_limit_pct(
    symbol: str,
    trade_date: date,
    *,
    is_risk_warning: bool = False,
) -> float:
    """某标的在某交易日的有效涨跌幅（标量版）。"""
    base = board_limit_pct(symbol)
    if is_gem(symbol) and trade_date < GEM_20PCT_LIMIT_START_DATE:
        base = MAIN_BOARD_LIMIT
    if (
        base == MAIN_BOARD_LIMIT
        and is_risk_warning
        and trade_date < MAIN_BOARD_ST_LIMIT_CHANGE_DATE
    ):
        return LEGACY_MAIN_BOARD_ST_LIMIT
    return base


def polars_price_limit_pct(
    symbol: pl.Expr,
    trade_date: pl.Expr,
    is_risk_warning: pl.Expr,
) -> pl.Expr:
    """向量化 :func:`price_limit_pct`。"""
    growth = (
        symbol.str.starts_with("300")
        | symbol.str.starts_with("301")
        | symbol.str.starts_with("302")
    )
    star = symbol.str.starts_with("688") | symbol.str.starts_with("689")
    beijing = symbol.str.ends_with(".BJ")
    gem_pre_registration = (
        growth & ~beijing & (trade_date < pl.lit(GEM_20PCT_LIMIT_START_DATE))
    )
    is_non_main = (growth | star | beijing) & ~gem_pre_registration
    base = (
        pl.when(gem_pre_registration).then(MAIN_BOARD_LIMIT)
        .when(growth | star).then(GROWTH_BOARD_LIMIT)
        .when(beijing).then(BEIJING_BOARD_LIMIT)
        .otherwise(MAIN_BOARD_LIMIT)
    )
    legacy_main_st = (
        is_risk_warning.fill_null(False)
        & ~is_non_main
        & (trade_date < pl.lit(MAIN_BOARD_ST_LIMIT_CHANGE_DATE))
    )
    return (
        pl.when(legacy_main_st).then(LEGACY_MAIN_BOARD_ST_LIMIT)
        .otherwise(base)
        .cast(pl.Float64)
    )


def polars_is_risk_warning_name(name: pl.Expr) -> pl.Expr:
    return name.fill_null("").str.to_uppercase().str.contains("ST", literal=True)


# ================================================================
# 上市初期无涨跌幅窗口
# ================================================================
def no_limit_window_days(symbol: str, listing_date: date | None) -> int:
    """上市初期无涨跌幅限制的交易日窗口数；0 = 不适用（老股/无上市日）。"""
    if listing_date is None:
        return 0
    if is_beijing(symbol):
        return NO_LIMIT_WINDOW_TRADING_DAYS_BJ if listing_date >= BJ_OPENING_DATE else 0
    if is_gem(symbol):
        return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= GEM_REGISTRATION_DATE else 0
    if is_star(symbol):
        return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= STAR_REGISTRATION_DATE else 0
    return NO_LIMIT_WINDOW_TRADING_DAYS if listing_date >= MAIN_BOARD_REGISTRATION_DATE else 0


def no_limit_window_margin_days(symbol: str) -> int:
    """窗口的日历天安全边际（北交所 3 天，其余 15 天）。"""
    return (
        NO_LIMIT_CALENDAR_MARGIN_DAYS_BJ
        if is_beijing(symbol)
        else NO_LIMIT_CALENDAR_MARGIN_DAYS
    )


def parse_listing_date(value: object) -> date | None:
    """instruments 维表 `listing_date` 列值 → date（兼容 str / date / datetime / None）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def is_no_limit_day(
    symbol: str,
    listing_date: date | None,
    trade_date: date,
    *,
    day_rank: int | None = None,
) -> bool:
    """`trade_date` 是否落在上市初期无涨跌幅窗口内（API 层与实时路径共用）。

    `day_rank` 提供时（该 symbol 日K按日期升序的序号，上市首日=1）精确按交易日数
    判定；否则退化为 `listing_date + 保守日历天边际` 的近似。
    """
    days = no_limit_window_days(symbol, listing_date)
    if days == 0 or listing_date is None or trade_date < listing_date:
        return False
    boundary = listing_date + timedelta(days=no_limit_window_margin_days(symbol))
    if trade_date > boundary:
        return False
    return day_rank is None or day_rank <= days


# ================================================================
# 涨跌停价（整数分、half-up）
# ================================================================
def polars_limit_price(previous: pl.Expr, limit_pct: pl.Expr, *, up: bool) -> pl.Expr:
    """交易所口径涨跌停价：先转整数分，再 half-up 取整到分。

    不能直接 `previous * (1 ± pct)` —— 浮点累加会让约 1% 的价位差一分钱，
    而差一分钱就足以让「是否触及涨停」的判定翻转。
    """
    sign = 1 if up else -1
    numerator = ((1 + sign * limit_pct) * 100).round(0).cast(pl.Int64)
    cents = (previous * 100 + 0.5).floor().cast(pl.Int64)
    return ((cents * numerator + 50) // 100) / 100


def limit_price(previous: float, limit_pct: float, *, up: bool) -> float | None:
    """标量版 :func:`polars_limit_price`。"""
    if previous is None or limit_pct is None:
        return None
    sign = 1 if up else -1
    numerator = int(round((1 + sign * limit_pct) * 100))
    cents = int(np.floor(previous * 100 + 0.5))
    return ((cents * numerator + 50) // 100) / 100


def numpy_limit_price(
    previous: np.ndarray,
    limit_pct: np.ndarray,
    *,
    up: bool,
) -> np.ndarray:
    """NumPy 版 :func:`polars_limit_price`（回测矩阵路径）。"""
    sign = 1 if up else -1
    numerator = np.rint((1.0 + sign * limit_pct) * 100.0).astype(np.int64)
    result = np.full(previous.shape, np.nan, dtype=np.float64)
    finite = np.isfinite(previous)
    cents = np.floor(previous[finite] * 100.0 + 0.5).astype(np.int64)
    result[finite] = (
        ((cents * numerator[finite] + 50) // 100).astype(np.float64) / 100.0
    )
    return result


def limit_pct_vector(symbols: Sequence[str], names: Sequence[str]) -> np.ndarray:
    """回测矩阵用：每个标的的**当前**有效幅度（不含日期维度）。"""
    return np.fromiter(
        (
            LEGACY_MAIN_BOARD_ST_LIMIT
            if board_limit_pct(s) == MAIN_BOARD_LIMIT and is_risk_warning_name(n)
            else board_limit_pct(s)
            for s, n in zip(symbols, names, strict=True)
        ),
        dtype=np.float64,
        count=len(symbols),
    )


__all__ = [
    "BEIJING_BOARD_LIMIT",
    "BJ_OPENING_DATE",
    "GEM_20PCT_LIMIT_START_DATE",
    "GEM_REGISTRATION_DATE",
    "GROWTH_BOARD_LIMIT",
    "LEGACY_MAIN_BOARD_ST_LIMIT",
    "MAIN_BOARD_LIMIT",
    "MAIN_BOARD_REGISTRATION_DATE",
    "MAIN_BOARD_ST_LIMIT_CHANGE_DATE",
    "NO_LIMIT_CALENDAR_MARGIN_DAYS",
    "NO_LIMIT_CALENDAR_MARGIN_DAYS_BJ",
    "NO_LIMIT_WINDOW_TRADING_DAYS",
    "NO_LIMIT_WINDOW_TRADING_DAYS_BJ",
    "STAR_REGISTRATION_DATE",
    "board_limit_pct",
    "is_beijing",
    "is_gem",
    "is_no_limit_day",
    "is_risk_warning_name",
    "is_star",
    "limit_pct_vector",
    "limit_price",
    "no_limit_window_days",
    "no_limit_window_margin_days",
    "numpy_limit_price",
    "parse_listing_date",
    "polars_is_risk_warning_name",
    "polars_limit_price",
    "polars_price_limit_pct",
    "price_limit_pct",
]
