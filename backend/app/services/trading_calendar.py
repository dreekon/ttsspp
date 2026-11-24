# -*- coding: utf-8 -*-
"""A 股交易日历 —— 单一权威源。

## 为什么需要它

在此之前「哪天开市」这件事全仓有 7 处各写各的近似实现，其中多处是
`if day.weekday() < 5`（直接跳周末）。2026 年这样会**把 19 个节假日误判成交易日**
（春节 5 天、国庆 5 天、清明/劳动/中秋等），后果是回补脚本对休市日反复拉取空数据
而看不出错 —— 静默的 19 天偏差，远不如一个报错的 1 天偏差好排查。

`data/kline_daily/` 的分区名就是日期，本身是权威的，但反查分区只能回答「历史某天
开了市」，回答不了「今天开没开」，也无法在盘前使用。

## 数据来源

主源 AxData `trade_cal`（本机 8666，纯 HTTP），一次 `/v1/query` 拿回全量：
实测 13162 行、`1990-12-19 ~ 2026-12-31`、8853 个交易日，含休市日与
`pretrade_date` / `next_trade_date` 字段。它只在采集脚本里用，不进 backend
运行时依赖（见 `scripts/ops/collect_trading_calendar.py`）。

2026-11-24 从 eltdx（通达信 7709）切到 AxData：覆盖从 2006-01-04 扩到
1990-12-19（与本地 `kline_daily` 分区起点对齐，旧口径下 3752 个交易日
「源端有、日历没有」），并去掉 eltdx 的 Non-Commercial 许可依赖与原生库。

表落盘后本模块不依赖任何数据源，只读 parquet。

## 已知边界

日历覆盖到**当年年末**（AxData 侧数据范围）；次年休市安排要等国务院
11-12 月公布后由深交所月历补进来（`--year 0`，周六 10:00 跑）。
在那之前「下一个交易日」在日历尽头返回 None —— 调用方必须准备好近似
（`next_trading_day` 会返回 None，由上层决定如何退化，而不是悄悄按
周几猜）。
"""

from __future__ import annotations

import logging
import threading
from datetime import date, timedelta
from pathlib import Path

import polars as pl

logger = logging.getLogger(__name__)

# 交易日历表：单文件，~5000 行，不值得分区
CALENDAR_FILE = "trading_calendar/all.parquet"

_SCHEMA = {
    "date": pl.Date,
    "is_open": pl.Boolean,
    "source": pl.Utf8,
    "updated_at": pl.Datetime("us"),
}

_RELOAD_TTL_S = 300.0  # 日历每天只变一次，5 分钟够用；避免每次判定都读盘

_lock = threading.Lock()
# (取数时刻, 来源文件, 表)。**必须带来源路径**：同一进程内测试/多数据目录部署会
# 交替读不同 data_dir，只按时间缓存会把上一个目录的日历当成这个目录的答案
# （2026-11 实测：助手覆盖率检查在 tmp 数据目录里读到了仓库根的日历）。
_cache: tuple[float, Path | None, pl.DataFrame | None] = (0.0, None, None)


def _calendar_path(data_dir: Path) -> Path:
    return data_dir / CALENDAR_FILE


def calendar_path(data_dir: Path) -> Path:
    """暴露路径给采集脚本 / 迁移工具。"""
    return _calendar_path(data_dir)


def load(data_dir: Path, *, force: bool = False) -> pl.DataFrame | None:
    """读日历表；不存在返回 None（调用方据此退化，不抛）。"""
    global _cache
    import time as _time

    now = _time.monotonic()
    path = _calendar_path(data_dir).resolve()
    with _lock:
        at, cached_path, df = _cache
        if not force and at and cached_path == path and (now - at) < _RELOAD_TTL_S:
            return df

    if not path.exists():
        with _lock:
            _cache = (now, path, None)
        return None
    try:
        df = pl.read_parquet(path).select(list(_SCHEMA))
    except Exception:  # noqa: BLE001 — 日历坏了不能拖垮调用方
        logger.warning("交易日历读取失败: %s", path, exc_info=True)
        with _lock:
            _cache = (now, path, None)
        return None
    with _lock:
        _cache = (now, path, df)
    return df


def warm(data_dir: Path) -> None:
    """进程启动时预热；失败静默（日历缺失是允许的）。"""
    try:
        df = load(data_dir, force=True)
        if df is not None:
            logger.info("交易日历已加载: %d 行, %s ~ %s", df.height,
                        df["date"].min(), df["date"].max())
    except Exception:  # noqa: BLE001
        logger.warning("交易日历预热失败", exc_info=True)


def _open_dates(df: pl.DataFrame) -> set[date]:
    return set(df.filter(pl.col("is_open"))["date"].to_list())


def is_trading_day(day: date, data_dir: Path) -> bool | None:
    """`day` 是否交易日。

    None 只表示**日历没有资格回答**：表不存在，或该日超出已知日历范围
    （未来日期）。范围内的周末/节假日一律 False —— 以前这里把「表里查不到」
    和「超出范围」混为一谈，导致周六返回 None 而非 False。
    """
    # 周末零成本直判，不需要日历也能确定休市
    if day.weekday() >= 5:
        return False
    df = load(data_dir)
    if df is None:
        return None
    lo, hi = df["date"].min(), df["date"].max()
    if day < lo or day > hi:
        return None
    return day in _open_dates(df)


def trading_days(start: date, end: date, data_dir: Path) -> list[date]:
    """[start, end] 内的交易日（升序）。

    日历覆盖不到的部分**不会静默补齐**：只返回表里真实存在的交易日。
    需要「近似值」的调用方应自行处理边界，避免再次引入跳周末的错误。
    """
    df = load(data_dir)
    if df is None:
        return []
    sub = df.filter(
        (pl.col("date") >= start) & (pl.col("date") <= end) & pl.col("is_open")
    )
    return sorted(sub["date"].to_list())


def previous_trading_day(day: date, data_dir: Path, *, include_self: bool = False) -> date | None:
    """`day` 之前（含自身，若 include_self）最近的交易日。日历不覆盖则 None。"""
    df = load(data_dir)
    if df is None:
        return None
    lo = df["date"].min()
    sub = df.filter(pl.col("date") < day) if not include_self else df.filter(pl.col("date") <= day)
    if sub.height == 0:
        return None
    if day < lo:
        return None
    opens = sub.filter(pl.col("is_open"))
    if opens.height == 0:
        return None
    return opens["date"].max()


def next_trading_day(day: date, data_dir: Path, *, max_scan: int = 15) -> date | None:
    """`day` 之后最近的交易日。

    日历通常止于「最近一个已收盘交易日」，此后的日期没有数据。因此在日历尽头
    附近会返回 None —— **这是刻意的**：与其按周几给出一个可能撞节假日的假答案，
    不如显式让上层知道「这里没有权威数据」。
    """
    df = load(data_dir)
    if df is None:
        return None
    hi = df["date"].max()
    if day > hi:
        return None
    sub = df.filter((pl.col("date") > day) & (pl.col("date") <= min(hi, day + timedelta(days=max_scan))) & pl.col("is_open"))
    if sub.height == 0:
        return None
    return sub["date"].min()


def upsert(data_dir: Path, dates: list[date], *, source: str) -> int:
    """写入/更新若干交易日的日历，返回新增行数（已存在的不计入）。

    只会写 is_open=True 的行 —— 休市日不落盘，判定时「表里没有」等同于休市，
    但**必须配合日期范围检查**（见 is_trading_day 的 lo/hi 判定），否则表外的
    未来日期会被误判成休市。
    """
    global _cache
    if not dates:
        return 0
    import time as _time

    from datetime import datetime

    now_dt = datetime.now()
    path = _calendar_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)

    new = pl.DataFrame(
        {
            "date": dates,
            "is_open": [True] * len(dates),
            "source": [source] * len(dates),
            "updated_at": [now_dt] * len(dates),
        },
        schema=_SCHEMA,
    )

    if path.exists():
        try:
            old = pl.read_parquet(path).select(list(_SCHEMA))
        except Exception:  # noqa: BLE001
            logger.warning("旧日历损坏，整体重建: %s", path)
            old = None
        if old is not None:
            before = old.height
            merged = (
                pl.concat([old, new], how="vertical")
                .unique(subset=["date"], keep="last")
                .sort("date")
            )
            added = merged.height - before
        else:
            merged, added = new.sort("date"), new.height
    else:
        merged, added = new.sort("date"), new.height

    tmp = path.with_suffix(".tmp")
    merged.write_parquet(tmp)
    tmp.replace(path)

    with _lock:
        _cache = (0.0, None, None)  # 让下次读盘拿到新内容
    return added


def ensure_weekdays(data_dir: Path, start: date, end: date) -> int:
    """把 [start, end] 的工作日用**近似**补齐（跳周末），作为日历的兜底底座。

    仅用于日历表首次创建时的历史回填：节假日会被误判为交易日，但随后
    `collect_trading_calendar.py` 会用 AxData `trade_cal` 的真日历覆盖修正
    （keep="last"）。日常运行**不应**调用它。
    """
    days = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return upsert(data_dir, days, source="weekday_approx")
