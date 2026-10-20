"""当日分时内存缓冲 — 由实时快照轮询累积出当日分钟K (不落盘)。

为什么需要它
------------
盘中点个股看不到当日分时, 根因是**当日分钟K没有任何数据源能提供**:

- LGDB 桥 (10.10.10.10:3021) 是历史库 —— 同一请求对昨日正常返回, 对当日返回
  `{"data": []}`, 当日须盘后才入库;
- TickFlow 全量分钟能力 (Cap.INTRADAY_UNIVERSE) 未授予;
- fuyao 插件自述「分钟未接入, 自动回退 TickFlow」。

而唯一能拿到当日价格的实时快照 (realtime 数据集) 只是**某一瞬间的状态**
(`last/prev_close/open/high/low/volume/amount/...`), 不是序列 —— 单条快照
画不出分时线。本模块把每轮全市场快照聚合成分钟K, 供 `/api/kline/minute` 读取。

口径 (与分钟K契约对齐)
----------------------
- **桶**: 北京时间自然分钟, 09:30..11:30 与 13:01..15:00, 共 241 个
  (与项目「全天 241 根 = 09:30 竞价根 + 15:00 收盘根」口径一致)。
  13:00 的快照归入 13:01 根 —— 官方分钟K无 13:00 标签。
- **OHLC**: 桶内首/末快照价为 open/close, 桶内极值为 high/low。
- **volume/amount**: 桶内**增量**之和。快照的 volume/amount 是当日累计值,
  直接当分钟量会覆盖正确值, 故必须取相邻两轮差值 —— 复用 quote_service 已算好的
  `_volume_delta`, 不重复计算。
- **单位**: volume = 手, amount = 元, 与分钟K契约一致 (数据源边界已归一:
  fuyao `_map_snapshot_row(volume_to_hand=True)`、lgdb.yaml `realtime` transforms
  `value / 100`)。
- **只接受连续竞价时段内的快照** (按快照自身 timestamp 判定, 非服务端时间):
  收盘后数据源若继续返回竞价前旧价, 不会污染收盘根; 非当日的陈旧快照直接丢弃。
- **跨日自动清空**; 进程重启即失 (不落盘, 零存量数据风险)。

设计边界
--------
- 只累积**股票** (quote_service 的 stock_records)。指数分钟K本就无本地存储,
  ETF 走独立链路, 均不在本模块职责内。
- 不落盘。若要供策略/回测消费 (路线 B: 需另行确认 volume 增量与断轮的口径),
  见二开台账 `docs/secondary-development-changelog.md` 的 A2 条目。
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

import numpy as np
import polars as pl

from app.market_time import CN_TZ, cn_today

logger = logging.getLogger(__name__)

# 桶数量: 上午 09:30..11:30 (121) + 下午 13:01..15:00 (120) = 241
BUCKET_COUNT = 241
_MORNING_START_MIN = 9 * 60 + 30      # 09:30
_MORNING_END_MIN = 11 * 60 + 30       # 11:30
_AFTERNOON_START_MIN = 13 * 60        # 13:00
_AFTERNOON_END_MIN = 15 * 60          # 15:00
# 13:01 对应的桶号 (13:00 与 13:01 共用该桶)
_AFTERNOON_FIRST_BUCKET = 121

# 每桶列序: open / high / low / close / volume / amount
_COL_OPEN, _COL_HIGH, _COL_LOW, _COL_CLOSE, _COL_VOL, _COL_AMT = range(6)

# 内存上限: 全市场约 5.3k 只 x 241 桶 x 6 列 x 8B ≈ 61MB, 留一倍余量
_DEFAULT_MAX_SYMBOLS = 12000

_MINUTE_SCHEMA: dict[str, Any] = {
    "datetime": pl.Utf8,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,
    "amount": pl.Float64,
}

# 落盘 (kline_minute 分区) 用的完整 schema — 多 symbol + source 列
# (source="intraday_buffer" 标记快照合成口径, 与官方盘后数据可区分)
_PERSIST_SCHEMA: dict[str, Any] = {
    "symbol": pl.Utf8,
    **_MINUTE_SCHEMA,
    "source": pl.Utf8,
}


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=_MINUTE_SCHEMA)


def _empty_persist_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=_PERSIST_SCHEMA)


def bucket_index(dt: datetime) -> int | None:
    """北京时间 datetime → 当日分钟桶号 (0..240); 非连续竞价分钟返回 None。

    13:00 与 13:01 共用桶 121 (官方分钟K无 13:00 标签, 见模块 docstring)。
    """
    mod = dt.hour * 60 + dt.minute
    if _MORNING_START_MIN <= mod <= _MORNING_END_MIN:
        return mod - _MORNING_START_MIN
    if _AFTERNOON_START_MIN <= mod <= _AFTERNOON_END_MIN:
        return _AFTERNOON_FIRST_BUCKET + max(mod - _AFTERNOON_START_MIN - 1, 0)
    return None


def bucket_label(trade_date: date, idx: int) -> str:
    """桶号 → 'YYYY-MM-DD HH:MM:00' (北京墙钟, 与分钟K契约同格式)。"""
    if idx <= _MORNING_END_MIN - _MORNING_START_MIN:
        mod = _MORNING_START_MIN + idx
    else:
        mod = _AFTERNOON_START_MIN + 1 + (idx - _AFTERNOON_FIRST_BUCKET)
    return f"{trade_date.isoformat()} {mod // 60:02d}:{mod % 60:02d}:00"


class IntradayBuffer:
    """线程安全的当日分钟K内存缓冲 (按 symbol 惰性分配 241 行 x 6 列数组)。

    生产者: quote_service 每轮全市场快照后 update() 一次。
    消费者: /api/kline/minute 当日分支 frame() 取序列。
    """

    def __init__(self, max_symbols: int = _DEFAULT_MAX_SYMBOLS) -> None:
        self._lock = threading.Lock()
        self._bars: dict[str, np.ndarray] = {}
        self._date: date | None = None
        self._max_symbols = max_symbols
        self._updates = 0
        self._rejected = 0

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    def update(
        self,
        records: Iterable[dict],
        deltas: dict[str, tuple[float, float]] | None,
        fetched_at_ms: float,
    ) -> int:
        """吸收一轮快照, 返回本轮被接受的标的数。

        records 为 quote_service 解析后的全市场股票快照 (含 last_price /
        volume / amount / timestamp); deltas 为该轮相邻快照的累计量额差值
        (`{symbol: (Δvolume[手], Δamount[元])}`, 可为空 —— 首轮/开盘保护/暂停恢复时
        quote_service 会给空 dict, 此时只更新价格、量额按 0 计)。
        """
        today = cn_today()
        with self._lock:
            if self._date != today:
                # 跨日/首次: 清空上一交易日缓冲
                self._bars.clear()
                self._date = today
                self._updates = 0
                self._rejected = 0

        deltas = deltas or {}
        accepted = 0
        for rec in records:
            symbol = rec.get("symbol")
            price = rec.get("last_price")
            if not symbol or not isinstance(price, (int, float)) or price <= 0:
                continue

            # 快照自身时间戳优先 (真实成交时间), 缺失才退回本轮拉取时刻
            ts = rec.get("timestamp")
            if not isinstance(ts, (int, float)) or ts <= 0:
                ts = fetched_at_ms
            try:
                dt = datetime.fromtimestamp(ts / 1000.0, tz=CN_TZ)
            except (ValueError, OSError, TypeError):
                continue
            if dt.date() != today:
                continue  # 陈旧快照 (停牌/源侧未更新) 不参与当日分时
            idx = bucket_index(dt)
            if idx is None:
                continue  # 非连续竞价分钟 (集合竞价/午休/收盘后)

            key = str(symbol)
            dv, da = deltas.get(key, (0.0, 0.0))
            with self._lock:
                arr = self._bars.get(key)
                if arr is None:
                    if len(self._bars) >= self._max_symbols:
                        self._rejected += 1
                        continue
                    arr = np.full((BUCKET_COUNT, 6), np.nan, dtype=np.float64)
                    self._bars[key] = arr
                accepted += 1
                row = arr[idx]
                if np.isnan(row[_COL_OPEN]):
                    row[_COL_OPEN] = price
                    row[_COL_HIGH] = price
                    row[_COL_LOW] = price
                else:
                    if price > row[_COL_HIGH]:
                        row[_COL_HIGH] = price
                    if price < row[_COL_LOW]:
                        row[_COL_LOW] = price
                row[_COL_CLOSE] = price
                row[_COL_VOL] = (0.0 if np.isnan(row[_COL_VOL]) else row[_COL_VOL]) + float(dv)
                row[_COL_AMT] = (0.0 if np.isnan(row[_COL_AMT]) else row[_COL_AMT]) + float(da)

        if accepted:
            with self._lock:
                self._updates += 1
        return accepted

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def frame(self, symbol: str) -> pl.DataFrame:
        """该标的当日已形成的分钟K (时间升序); 无数据返回空 DataFrame。

        返回列与 /api/kline/minute 的 rows 契约一致:
        datetime / open / high / low / close / volume / amount。
        """
        today = cn_today()
        with self._lock:
            if self._date != today:
                return _empty_frame()
            arr = self._bars.get(str(symbol))
            if arr is None:
                return _empty_frame()
            trade_date = self._date
            snapshot = arr.copy()

        rows: list[dict[str, Any]] = []
        for idx in range(BUCKET_COUNT):
            row = snapshot[idx]
            if np.isnan(row[_COL_OPEN]):
                continue
            vol = row[_COL_VOL]
            amt = row[_COL_AMT]
            rows.append({
                "datetime": bucket_label(trade_date, idx),
                "open": float(row[_COL_OPEN]),
                "high": float(row[_COL_HIGH]),
                "low": float(row[_COL_LOW]),
                "close": float(row[_COL_CLOSE]),
                "volume": 0.0 if np.isnan(vol) else float(vol),
                "amount": 0.0 if np.isnan(amt) else float(amt),
            })
        if not rows:
            return _empty_frame()
        return pl.DataFrame(rows, schema=_MINUTE_SCHEMA)

    def tracked_symbols(self) -> int:
        """当前缓冲内的标的数 (仅当日)。"""
        with self._lock:
            if self._date != cn_today():
                return 0
            return len(self._bars)

    def dump_all(self) -> pl.DataFrame:
        """全市场当日已形成分钟K一次性导出 (kline_minute 落盘用)。

        返回列: symbol / datetime / open / high / low / close / volume / amount
        / source(恒 "intraday_buffer") — 与 kline_minute 分区 schema 对齐,
        source 列标记快照合成口径 (官方盘后数据入库后可区分/覆盖)。
        空缓冲/跨日返回空 DataFrame。
        """
        today = cn_today()
        with self._lock:
            if self._date != today:
                return _empty_persist_frame()
            trade_date = self._date
            items = [(sym, arr.copy()) for sym, arr in self._bars.items()]

        rows: list[dict[str, Any]] = []
        for sym, snapshot in items:
            for idx in range(BUCKET_COUNT):
                row = snapshot[idx]
                if np.isnan(row[_COL_OPEN]):
                    continue
                vol = row[_COL_VOL]
                amt = row[_COL_AMT]
                rows.append({
                    "symbol": sym,
                    "datetime": bucket_label(trade_date, idx),
                    "open": float(row[_COL_OPEN]),
                    "high": float(row[_COL_HIGH]),
                    "low": float(row[_COL_LOW]),
                    "close": float(row[_COL_CLOSE]),
                    "volume": 0.0 if np.isnan(vol) else float(vol),
                    "amount": 0.0 if np.isnan(amt) else float(amt),
                    "source": "intraday_buffer",
                })
        if not rows:
            return _empty_persist_frame()
        return pl.DataFrame(rows, schema=_PERSIST_SCHEMA)

    def stats(self) -> dict[str, Any]:
        """缓冲状态 (给 /api/intraday/status 核对用)。"""
        with self._lock:
            same_day = self._date == cn_today()
            return {
                "date": self._date.isoformat() if self._date else None,
                "symbols": len(self._bars) if same_day else 0,
                "updates": self._updates if same_day else 0,
                "rejected": self._rejected if same_day else 0,
            }

    def reset(self) -> None:
        """清空缓冲 (测试与手动重置用)。"""
        with self._lock:
            self._bars.clear()
            self._date = None
            self._updates = 0
            self._rejected = 0
