"""AxData 数据源插件 provider。

数据集 (plugin.yaml 同源声明): `daily` / `realtime` / `minute` / `full_minute` /
`adj_factor` / `depth5` / `financial`。

`adj_factor` 走**除权除息事件 + 交易所公式**, 不是 AxData 现成的两个因子接口
(全量实测两个都不可用, 机理见 `mapping.adj_factor_from_events` 上方注释)。
该口径与 fuyao 插件同源: 全量对拍 41,145 条事件, 41,120 条 (99.94%) 与 TSP
现有 fuyao 因子差异 < 1e-12。

两条通道
--------
- 历史 (`daily` / `minute` / `full_minute`) 走 `client.query_paged` → `/v1/query`
  只读 AxData 已入库数据;
- 实时 走 `client.request_interface*` → `/v1/request/tencent_realtime_snapshot`
  (唯一实测可用的实时接口: 11 码混合测试股票/ETF/LOF/指数全通, 且有 `empty_codes`
  显式回报。已排除 `stock_zh_a_spot_tx`(茅台字段错位) / `eastmoney_*`(push2delay
  延时 + 北交所后缀错) / `etf_realtime_rank_tdx` 做全量(榜单翻页漂移))。

节流 (D-2, 只在 provider 内实现, 不向 service 泄漏)
----------------------------------------------------
| 方法 | 上游行为 | 缓存 |
| --- | --- | --- |
| `get_realtime()` | 全市场按 500 码/批, ≈17 请求/轮 | 整轮 TTL=10s + 两轮最小间隔 15s |
| `get_realtime_symbols()` | 单请求 ≤500 码, 只拉缺口 | 按 symbol 记 (ts,row), TTL=5s |
| `get_realtime_indices()` | 同实时接口, 一次批量 | 复用 symbol 级缓存 |
失败一律**软失败** (返回上一轮缓存或 `[]` + WARNING), 绝不抛给轮询线程
(`docs/plugin-development.md`: realtime 软失败不阻断轮询)。历史通道相反:
明确失败必须抛 `ProviderRequestError`, 绝不返回「成功的空表」(AC-8)。

覆盖范围 (实测 2026-11-06)
--------------------------
- `daily`: 股票 + ETF/LOF/REIT 全覆盖 (7,596 行/交易日); **不含指数**
  (`000001.SH` 等返 0 行) → `asset_type="index"` 直接空手而归, 由调用方回退原源;
- `minute`: 覆盖起点 **2025-01-02** (上游只有这么多), 当日数据依赖 AxData 侧
  ingest, 未 ingest 时如实返回空, 绝不伪造;
- `realtime`: 全品种, 权益类 universe 取自 TSP 维表 (股票 + ETF/LOF 共 8,160 只)。
"""
from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from app.data_providers.base import ProviderRequestError
from app.data_providers.normalizer import DAILY_COLS
from app.indicators.pipeline import filter_halt_days
from app.market_time import cn_now, cn_today
from app.plugins.axdata import client as axdata_client
from app.plugins.axdata import mapping
from app.plugins.axdata.client import AxDataClient
from app.tickflow.repository import partition_parquets

logger = logging.getLogger(__name__)


def _local_daily_files(root: Path) -> list[str]:
    """本地 `kline_daily` 全部数据文件（兼容 `part-stream-*.parquet` 流式落盘命名）。

    逐分区取, 不再用 `* / "part.parquet"` 的 glob —— 后者匹配不到上游首写落下的
    stream 文件, 最新一天的 `close` 会静默缺失 (2026-11-09 实测)。
    """
    files: list[str] = []
    for day_dir in sorted(root.glob("date=*")):
        files.extend(str(p) for p in partition_parquets(day_dir))
    return files

# 只声明真实提供的数据集; 未声明 → provider_has_dataset 返回 False → 自动回退原源
# 插件声明顺序对齐 capabilities.CAPABILITY_REGISTRY (设置页卡片顺序)
_DATASETS = ("daily", "adj_factor", "realtime", "minute", "depth5", "financial", "full_minute")

# 日K 单窗口自然日跨度: 12 个交易日 ≈ 17 个自然日, 全市场约 9.1 万行
# (7,596 行/交易日), 贴着 /v1/query 的 10 万行上限但仍在限内;
# 标的数增长导致触顶时由 client.query_paged 自动切半, 不丢行。
DAILY_WINDOW_DAYS = 17
# 少标的时把窗口放大 (单标的 36 年 = 588 个窗口 → 118s, 放大到 1 年窗口后 36s):
# 唯一的硬约束是「每帧 ≤10 万行」, 与标的数成反比, 见 _daily_window_days。
DAILY_WINDOW_DAYS_MAX = 365
_DAILY_ROWS_PER_SYMBOL_PER_DAY = 0.7  # 250 交易日 / 365 自然日
_DAILY_MAX_ROWS_PER_WINDOW = 70_000  # 留 30% 余量给 limit=100000 的硬上限
DAILY_PAGE_LIMIT = axdata_client.PAGE_LIMIT_MAX
# 分钟表单请求的标的数: 300 × 242 根/日 ≈ 7.3 万行 < 10 万行上限
MINUTE_SYMBOL_CHUNK = 300

# 实时节流常量 (设计 D-2; 60s 轮询 + SSE 重绘 + 页面刷新共用同一轮)
RT_BATCH_SIZE = 500
RT_ROUND_TTL_S = 10.0
RT_MIN_ROUND_INTERVAL_S = 3.0
RT_SYMBOL_TTL_S = 5.0
# 全市场一轮按 500 码/批拆成 17 批: 串行时单轮 ≈14s, 分钟聚合会把跨分钟的量
# 记到结束那一分钟。6 路并发实测可压到 2~3s (上游腾讯单批 0.25s, 8 路并发无异常)。
RT_WORKERS = 6
# 单批重试: 首轮之外最多再试 2 次 (共 3 次), 退避 0.3s/0.8s。
RT_BATCH_RETRIES = 2
RT_RETRY_BACKOFF_S = (0.3, 0.8)
# 单批超时: 腾讯 500 码正常 0.25~0.35s, 给 3s 足够; 比整轮 10s 超时更快暴露
# 单批卡死, 避免一批拖满整轮而让分钟聚合跨桶。
RT_BATCH_TIMEOUT_S = 3.0

# 权益 universe (股票 + ETF/LOF) 维表缓存: 维表每日同步, 6 小时刷新一次足够
UNIVERSE_TTL_S = 6 * 3600.0
# AxData minute 表的覆盖起点 (实测 2025-01-02 存在, 更早恒空)
MINUTE_COVERAGE_START = date(2025, 1, 2)

# ---- adj_factor 常量 ----
# TDX 回退通道的单批标的数。实测 300 码 14.7s (3,264 行), 单码 0.22s;
# 单批过大只会拖长首字节, 且失败时重试代价高 → 取 200。
ADJ_EVENT_BATCH = 200

_REALTIME_INTERFACE = "tencent_realtime_snapshot"
# 除权除息事件主源: 同花顺全市场 dump (每股口径, 含配股)。
# 为什么不是 TDX 事件表: `stock_capital_changes_tdx` **漏配股** (99 条配股事件里
# 98 条 c4=0), 会让 92 只股票的复权价错; 它只在主源不可用时回退。
_ADJ_EVENT_INTERFACE = "stock_adj_factor_fuyao"
_ADJ_EVENT_FALLBACK_INTERFACE = "stock_capital_changes_tdx"
# TDX 回退通道**必须**带 category=除权除息, 否则同一接口还会返回股本变化/
# 非流通股上市等无关事件。fuyao 主源没有这个参数。
_ADJ_EVENT_CATEGORY = "除权除息"
_DEPTH_INTERFACE = "stock_order_book_tdx"
_FIN_INCOME_INTERFACE = "stock_financial_income_fuyao"
_FIN_BALANCE_INTERFACE = "stock_financial_statement_tdx"
_FIN_CASHFLOW_INTERFACE = "stock_financial_report_sina"
_FIN_INDICATORS_INTERFACE = "stock_financial_indicators_fuyao"
_SHARES_INTERFACE = "stock_share_change_cninfo"
# 单批标的数: 实测 order_book 100 码 0.29s / 200 码 1.7s
DEPTH_BATCH = 200
# 财务三表单码单请求 (源端不支持批量语义: 资产负债表虽收逗号批量, 但 3 码要 31s)
FIN_INTERVAL_S = 0.05
# 财务历史期数: 与 fuyao 一致 (最近 8 期季报 ≈ 2 年)
FIN_HISTORY_PERIODS = 8
# 估值快照 (stock_valuations_fuyao) 单请求上限 100 码 (源端硬限制, 超出报
# 4003)。行情快照端点同样按 100 码取, 两个端点同批号对齐才好相除。
_VALUATION_BATCH = 100
_VALUATION_INTERFACE = "stock_valuations_fuyao"

_DAILY_FIELDS = ["ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount", "vol_unit"]
# 指数日K: 与 daily 同构, 但补 name/index_type 供上层识别品种与类别。
_INDEX_DAILY_FIELDS = [
    "ts_code", "trade_date", "open", "high", "low", "close",
    "vol", "amount", "vol_unit", "name", "index_type", "source",
]
_MINUTE_FIELDS = [
    "ts_code", "trade_date", "minute_time", "open", "high", "low", "close", "vol", "amount", "vol_unit",
]
# 实时只取需要的字段: 源端还返回五档盘口/估值等 50+ 字段, 全量返回纯属浪费带宽
_REALTIME_FIELDS = [
    "instrument_id", "symbol", "asset_type", "name", "quote_time", "last_price", "pre_close",
    "open", "high", "low", "change", "change_pct", "amplitude_pct", "volume", "amount",
]

# 维表相对路径 (TSP 自己的 data/ 目录, 只读; provider 绝不写 data/ 下任何文件)
_INSTRUMENT_TABLES = (
    ("instruments", "instruments.parquet"),
    ("instruments_etf", "instruments_etf.parquet"),
)


@dataclass
class AxDataConfig:
    """轻量 config shim: 让 custom loader 的 provider_has_dataset 能识别本 provider。"""

    name: str = "axdata"
    display_name: str = "axdata"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def availability() -> tuple[bool, str]:
    """`plugin.yaml` 的 check 探针: 三态 (服务不通 / 通但库空 / 就绪)。**永不抛**。

    只在后端启动/重载时跑 (loader._call_check), 绝不参与热路径。
    不可用时插件不注册进 `_PROVIDERS` → 设置页灰显并展示原因, 偏好自动回退 tickflow。
    """
    probe: AxDataClient | None = None
    try:
        probe = axdata_client.build_client(for_probe=True)
        health = probe.health()
        status = str(health.get("status") or "").lower()
        if status != "ok":
            detail = health.get("error") or health.get("detail") or health.get("http_status") or status
            return False, f"AxData API 未启动 ({probe.base_url}), 请先启动服务: {detail}"
        try:
            rows, count = probe.query("daily", fields=["ts_code", "trade_date"], limit=1)
        except ProviderRequestError as e:
            return False, f"AxData 已启动但 daily 表不可查: {e}"
        if not rows or count == 0:
            return False, "AxData 已启动但 daily 无数据 (未 ingest?)"
        return True, "ok"
    except Exception as e:  # noqa: BLE001 —— 探针不得把后端启动打断
        return False, f"AxData 探测失败: {type(e).__name__}: {e}"
    finally:
        if probe is not None:
            with contextlib.suppress(Exception):
                probe.close()


def probe_api_key(api_key: str) -> tuple[bool, str]:
    """设置页「先探后存」: 用候选 Token 实探一次 `/v1/query`。不落盘, 永不抛。

    AxData 默认 `auth_enabled=false` (回环免鉴权), 空 Token 也是合法输入 ——
    因此返回 True 才存 Key; 返回 False 时把服务端原因原样带出。
    """
    probe: AxDataClient | None = None
    try:
        probe = AxDataClient(token=api_key or "", timeout=axdata_client.PROBE_TIMEOUT_S)
        health = probe.health()
        if str(health.get("status") or "").lower() != "ok":
            return False, f"AxData API 未启动 ({probe.base_url})"
        probe.query("daily", fields=["ts_code"], limit=1)
        return True, "ok"
    except ProviderRequestError as e:
        message = str(e)
        if api_key:
            message = message.replace(api_key, "[已隐藏]")
        return False, message
    except Exception as e:  # noqa: BLE001
        return False, f"Key 探测失败: {type(e).__name__}"
    finally:
        if probe is not None:
            with contextlib.suppress(Exception):
                probe.close()


class AxDataProvider:
    """AxData(本地常驻 HTTP 数据平台) provider。"""

    name = "axdata"
    builtin = True
    # 非框架标准字段, 仅作能力提示: 本源的 get_realtime 已覆盖 ETF/LOF, quote_service
    # 据此跳过 3021 桥的 ETF 补齐, 否则同一轮会出现「axdata 的 ETF + 桥的 ETF」重复行。
    covers_etf_realtime = True
    # 分钟历史上游只有 2025-01-02 起 (RK-3), 供状态页标注覆盖起点, 不填补
    minute_history_days = 5

    def __init__(self, config: AxDataConfig | None = None, *, client: AxDataClient | None = None) -> None:
        """client 仅用于测试注入假客户端; 生产路径始终按环境变量/默认地址自建。"""
        self.config = config or AxDataConfig()
        self._client: AxDataClient | None = client
        self._lock = threading.RLock()
        # 实时整轮缓存: (monotonic_ts, rows)
        self._rt_round: tuple[float, list[dict[str, Any]]] | None = None
        self._rt_round_started = 0.0
        self._rt_round_hits = 0
        self._rt_symbol_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        # 权益 universe 缓存: (monotonic_ts, symbols)
        self._universe: tuple[float, list[str]] | None = None

    # ---- 生命周期 ----
    def close(self) -> None:
        """loader 重建注册表时会对每个 provider 调 close。"""
        if self._client is not None:
            with contextlib.suppress(Exception):
                self._client.close()
            self._client = None
        with self._lock:
            self._rt_round = None
            self._rt_symbol_cache.clear()
            self._universe = None

    def _get_client(self) -> AxDataClient:
        if self._client is None:
            self._client = AxDataClient()
        return self._client

    # ================================================================
    # daily
    # ================================================================
    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """日K → canonical 8 列 (不复权原始价, volume 手, amount 元)。"""
        frames = [
            df
            for df in self.iter_daily(
                symbols,
                start_time=start_time,
                end_time=end_time,
                asset_type=asset_type,
                on_chunk_done=on_chunk_done,
            )
            if not df.is_empty()
        ]
        if not frames:
            return mapping.empty_daily()
        # 窗口切分后理论上无重叠; 这里仍按 (symbol, date) 去重兜底, 避免上游窗口
        # 语义漂移时把同一行写两遍到 staging。
        return (
            pl.concat(frames, how="diagonal_relaxed")
            .unique(subset=["symbol", "date"], keep="last", maintain_order=True)
            .sort(["symbol", "date"])
        )

    def iter_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """按 ≤12 交易日窗口流式产出日K, 每帧 ≤10 万行 (供同步逐批落盘)。"""
        if not symbols:
            return
        if asset_type == "index":
            # 指数走独立的 core.index_daily 表 (AxData core.daily 无指数行)。
            # 2026-11-17 起 axdata 已入库 index_daily (19901219 起 ~57 万行/572 只),
            # 指数日K不再回退 TickFlow/fuyao。
            yield from self._iter_index_daily(symbols, start_time, end_time, on_chunk_done)
            return

        end_dt = end_time or cn_now()
        start_dt = start_time or (end_dt - timedelta(days=365))
        start_d, end_d = start_dt.date(), end_dt.date()
        if start_d > end_d:
            return

        wanted = _unique_symbols(symbols)
        if not wanted:
            logger.warning("axdata daily: %d 个入参标的无法归一成 symbol, 本轮空手而归", len(symbols))
            return

        windows = _date_windows(start_d, end_d, _daily_window_days(len(wanted)))
        total = len(windows)
        for index, (win_start, win_end) in enumerate(windows, 1):
            rows = self._query_daily(wanted, win_start, win_end)
            if on_chunk_done is not None:
                on_chunk_done(index, total)
            if not rows:
                logger.debug(
                    "provider=axdata table=daily window=%s~%s rows=0 (窗口内无数据)",
                    win_start, win_end,
                )
                continue
            df = mapping.daily_from_rows(rows, asset_type=asset_type, source=self.name)
            if df.is_empty():
                continue
            df = filter_halt_days(df, asset_type=asset_type)
            cols = [c for c in DAILY_COLS if c in df.columns]
            df = df.select(cols)
            logger.info(
                "provider=axdata table=daily window=%s~%s symbols=%d rows=%d",
                win_start, win_end, df["symbol"].n_unique(), df.height,
            )
            mapping.check_amount_scale(df)
            yield df

    def _query_daily(self, symbols: list[str], win_start: date, win_end: date) -> list[dict[str, Any]]:
        """单窗口查询 (窗口内自动分页切半), 返回原始行。"""
        rows: list[dict[str, Any]] = []
        for page in self._get_client().query_paged(
            "daily",
            fields=_DAILY_FIELDS,
            filters={"ts_code": symbols},
            start_date=mapping.date_to_vendor(win_start),
            end_date=mapping.date_to_vendor(win_end),
            page_limit=DAILY_PAGE_LIMIT,
        ):
            rows.extend(page)
        return rows

    def _iter_index_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        on_chunk_done: Callable[[int, int], None] | None,
    ) -> Iterator[pl.DataFrame]:
        """指数日K ← AxData `index_daily` 表 (按自然日窗口流式产出)。

        与 `daily` 表分开: 指数点位是交易所/中证编制发布的合成值, 不是成交明细,
        因此**不能套用 `filter_halt_days` 的零成交判据** —— 债券/货币类指数无成交日
        仍有有效点位 (2026-11-13 399299.SZ 深信中低 volume=0 但 close=253.089)。
        `index_daily` 已由 AxData 侧按源原样入库, 这里只做列映射, 不做停牌过滤。
        """
        end_dt = end_time or cn_now()
        start_dt = start_time or (end_dt - timedelta(days=365))
        start_d, end_d = start_dt.date(), end_dt.date()
        if start_d > end_d:
            return

        wanted = _unique_symbols(symbols)
        if not wanted:
            logger.warning("axdata index_daily: %d 个入参标的无法归一成 symbol, 本轮空手而归",
                           len(symbols))
            return

        windows = _date_windows(start_d, end_d, _daily_window_days(len(wanted)))
        total = len(windows)
        for i, (win_start, win_end) in enumerate(windows, 1):
            rows: list[dict[str, Any]] = []
            for page in self._get_client().query_paged(
                "index_daily",
                fields=_INDEX_DAILY_FIELDS,
                filters={"ts_code": wanted},
                start_date=mapping.date_to_vendor(win_start),
                end_date=mapping.date_to_vendor(win_end),
                page_limit=DAILY_PAGE_LIMIT,
            ):
                rows.extend(page)
            if on_chunk_done is not None:
                on_chunk_done(i, total)
            if not rows:
                logger.debug("provider=axdata table=index_daily window=%s~%s rows=0", win_start, win_end)
                continue
            df = mapping.index_daily_from_rows(rows, source=self.name)
            if df.is_empty():
                continue
            logger.info(
                "provider=axdata table=index_daily window=%s~%s symbols=%d rows=%d",
                win_start, win_end, df["symbol"].n_unique(), df.height,
            )
            yield df

    # ================================================================
    # realtime
    # ================================================================
    def get_realtime(self) -> list[dict[str, Any]]:
        """全市场实时快照 (股票 + ETF/LOF) → realtime 行契约。**软失败**。

        缓存纪律 (D-2): 整轮结果 TTL=10s, 且两轮之间最小间隔 15s —— 60s 轮询、
        SSE 重绘、页面刷新共用同一轮; 窗口内重复调用直接返回缓存帧, **不产生上游请求**。
        """
        now = time.monotonic()
        with self._lock:
            cached = self._rt_round
            if cached is not None:
                if now - cached[0] <= RT_ROUND_TTL_S:
                    self._rt_round_hits += 1
                    logger.debug("axdata realtime 命中整轮缓存 (age=%.1fs, 累计 %d 次)",
                                 now - cached[0], self._rt_round_hits)
                    return list(cached[1])
                if now - self._rt_round_started < RT_MIN_ROUND_INTERVAL_S:
                    # 最小轮间隔内: 宁可返回上一轮 (最多 15s 旧), 也不打上游
                    self._rt_round_hits += 1
                    logger.debug("axdata realtime 处于最小轮间隔 (%.1fs < %.1fs), 复用上一轮",
                                 now - self._rt_round_started, RT_MIN_ROUND_INTERVAL_S)
                    return list(cached[1])
            self._rt_round_started = now

        rows = self._fetch_realtime_round()
        if rows is None:
            with self._lock:
                stale = self._rt_round
            if stale is not None:
                logger.warning("axdata 实时整轮失败, 沿用上一轮缓存 %d 条 (软失败, 不阻断轮询)", len(stale[1]))
                return list(stale[1])
            logger.warning("axdata 实时整轮失败且无缓存, 本轮返回空 (quote_freshness 将标 stale)")
            return []

        with self._lock:
            self._rt_round = (now, rows)
        logger.info("provider=axdata table=realtime rows=%d (全市场一轮)", len(rows))
        return rows

    def _fetch_realtime_round(self) -> list[dict[str, Any]] | None:
        """整轮取数: 按 500 码/批并发打上游, 单批失败重试。整轮全失败 → None。"""
        universe = self._equity_universe()
        if not universe:
            logger.warning("axdata 实时: universe 为空 (维表缺失?), 本轮空手而归")
            return None

        batches = list(_chunked(universe, RT_BATCH_SIZE))
        started = time.monotonic()
        results = self._fetch_batches_concurrently(batches, asset_type="stock")

        elapsed = time.monotonic() - started
        records: list[dict[str, Any]] = []
        empty_codes: list[str] = []
        failed_batches = 0
        for rows, meta, error in results:
            if error is not None:
                failed_batches += 1
                logger.warning("axdata 实时单批失败 (重试后仍失败): %s", error)
                continue
            empty = meta.get("empty_codes") if meta else None
            if isinstance(empty, list) and empty:
                empty_codes.extend(str(c) for c in empty)
            records.extend(mapping.realtime_from_rows(rows))

        if not records:
            logger.warning(
                "axdata 实时整轮无数据: %d/%d 批失败, 耗时 %.1fs",
                failed_batches, len(batches), elapsed,
            )
            return None
        if empty_codes:
            preview = ", ".join(empty_codes[:10])
            logger.warning(
                "axdata 实时: %d 个代码源端无行情 (样例: %s%s)",
                len(empty_codes), preview, " …" if len(empty_codes) > 10 else "",
            )
        if failed_batches:
            logger.warning(
                "axdata 实时: %d/%d 批失败, 本轮缺行 %d 条 (耗时 %.1fs)",
                failed_batches, len(batches), len(records), elapsed,
            )
        logger.info(
            "axdata 实时整轮完成: %d 条 / %d 批 / 请求 %d 码 / %.1fs",
            len(records), len(batches), len(universe), elapsed,
        )
        return records

    def _fetch_batches_concurrently(
        self,
        batches: list[list[str]],
        *,
        asset_type: str,
    ) -> list[tuple[list[dict[str, Any]], dict[str, Any] | None, Exception | None]]:
        """并发拉取多批, 单批带重试。结果顺序与 `batches` 一致 (落盘可复现)。

        每批独立重试 (指数退避), 单批最终失败只影响该批, 不整轮丢弃 —— 与
        原有串行路径的软失败语义一致。`httpx.Client` 线程安全, 可共享。
        """
        if not batches:
            return []
        results: list[tuple[list[dict[str, Any]], dict[str, Any] | None, Exception | None] | None] = [
            None
        ] * len(batches)
        workers = max(1, min(RT_WORKERS, len(batches)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="axdata-rt") as pool:
            futures = {
                pool.submit(self._fetch_batch_with_retry, batch, asset_type=asset_type): index
                for index, batch in enumerate(batches)
            }
            for future in as_completed(futures):
                index = futures[future]
                try:
                    results[index] = future.result()
                except Exception as e:  # noqa: BLE001 — 单批异常不得拖垮整轮
                    results[index] = ([], None, e)
        return [item if item is not None else ([], None, RuntimeError("批次未返回")) for item in results]

    def _fetch_batch_with_retry(
        self,
        batch: list[str],
        *,
        asset_type: str,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None, Exception | None]:
        """单批取数: 首次 + 最多 `RT_BATCH_RETRIES` 次重试。"""
        client = self._get_client()
        last_error: Exception | None = None
        for attempt in range(RT_BATCH_RETRIES + 1):
            if attempt:
                delay = RT_RETRY_BACKOFF_S[min(attempt - 1, len(RT_RETRY_BACKOFF_S) - 1)]
                time.sleep(delay)
            try:
                rows, meta = client.request_interface_meta(
                    _REALTIME_INTERFACE,
                    params={"code": batch},
                    fields=_REALTIME_FIELDS,
                    timeout=RT_BATCH_TIMEOUT_S,
                )
                return rows, meta, None
            except ProviderRequestError as e:
                last_error = e
                logger.warning(
                    "axdata 实时单批失败 (%d 码, asset=%s, 第 %d/%d 次): %s",
                    len(batch), asset_type, attempt + 1, RT_BATCH_RETRIES + 1, e,
                )
        return [], None, last_error

    def get_realtime_symbols(
        self, symbols: list[str], *, asset_type: str = "stock"
    ) -> list[dict[str, Any]] | None:
        """按码补拉 (详情页/自选缺口) → realtime 行。TTL=5s 单 symbol 缓存, 不放大成全市场。

        返回 None 表示**取数失败** (与「成功但无数据」的 `[]` 区分, 上层据此决定
        是否保留上一轮), `asset_type` 仅为契约对齐 (本接口不限品种)。
        """
        wanted = _unique_symbols(symbols)
        if not wanted:
            return []
        now = time.monotonic()
        rows_out: list[dict[str, Any]] = []
        missing: list[str] = []
        with self._lock:
            for symbol in wanted:
                hit = self._rt_symbol_cache.get(symbol)
                if hit is not None and now - hit[0] <= RT_SYMBOL_TTL_S:
                    rows_out.append(hit[1])
                else:
                    missing.append(symbol)
        if not missing:
            return rows_out
        return self._fetch_symbols(missing, asset_type=asset_type, seed=rows_out)

    def get_realtime_indices(self, symbols: list[str]) -> list[dict[str, Any]] | None:
        """指数实时 (同 tencent 接口, 实测覆盖 000001.SH/399006.SZ/899050.BJ)。

        与 fuyao 不同, 本实现**不过滤 .BJ**: AxData 的北证50 (899050.BJ) 有行情。
        """
        wanted = _unique_symbols(symbols)
        if not wanted:
            return []
        return self._fetch_symbols(wanted, asset_type="index", seed=[])

    def _fetch_symbols(
        self, symbols: list[str], *, asset_type: str, seed: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """按码批量取实时 (≤500/请求), 结果写入 symbol 级缓存。"""
        out = list(seed)
        got: dict[str, dict[str, Any]] = {}
        failed = 0
        results = self._fetch_batches_concurrently(
            list(_chunked(symbols, RT_BATCH_SIZE)), asset_type=asset_type,
        )
        for rows, meta, error in results:
            if error is not None:
                failed += 1
                logger.warning("axdata 实时按码补拉失败 (asset=%s): %s", asset_type, error)
                continue
            empty = meta.get("empty_codes") if meta else None
            if isinstance(empty, list) and empty:
                logger.debug("axdata 实时按码补拉: %d 个代码源端无行情", len(empty))
            for record in mapping.realtime_from_rows(rows):
                got[record["symbol"]] = record

        now = time.monotonic()
        with self._lock:
            for symbol, record in got.items():
                self._rt_symbol_cache[symbol] = (now, record)
        out.extend(got.values())
        if failed and not got:
            return None
        # 缓存命中 + 本次新取到的行按「无重复」返回
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for record in out:
            key = record.get("symbol")
            if key in seen:
                continue
            seen.add(key)
            unique.append(record)
        logger.debug("axdata 实时按码 asset=%s 请求 %d 只, 命中 %d 条", asset_type, len(symbols), len(unique))
        return unique

    def _equity_universe(self) -> list[str]:
        """权益 universe (股票 + ETF/LOF), 6 小时缓存。

        取自 TSP 自己的维表 (`instruments` + `instruments_etf`): 资产分类只由维表
        决定, 不按代码前缀猜。维表缺失时退化为「AxData daily 最近窗口出现过的代码」,
        保证实时不至于整体空转 (并打 WARNING 留痕)。
        """
        now = time.monotonic()
        with self._lock:
            cached = self._universe
            if cached is not None and now - cached[0] <= UNIVERSE_TTL_S:
                return cached[1]
        symbols = self._read_dimension_symbols()
        if not symbols:
            symbols = self._universe_from_daily()
        with self._lock:
            self._universe = (now, symbols)
        if symbols:
            logger.info("axdata 实时 universe: %d 只 (股票 + ETF/LOF)", len(symbols))
        return symbols

    @staticmethod
    def _read_dimension_symbols() -> list[str]:
        """读 TSP 维表 symbol 列 (只读; 不含任何分类判断)。"""
        from app.config import settings

        symbols: set[str] = set()
        for sub, name in _INSTRUMENT_TABLES:
            path = settings.data_dir / sub / name
            if not path.exists():
                logger.debug("axdata universe: 维表不存在 %s", path)
                continue
            try:
                frame = pl.read_parquet(path, columns=["symbol"])
            except Exception as e:  # noqa: BLE001 —— 维表读不动就退化, 不阻断
                logger.warning("axdata universe: 维表读取失败 %s: %s", path, e)
                continue
            symbols.update(str(s) for s in frame["symbol"].to_list() if s)
        return sorted(symbols)

    def _universe_from_daily(self) -> list[str]:
        """维表不可用时的兜底 universe: AxData daily 最近窗口出现过的代码。"""
        end_d = cn_today()
        start_d = end_d - timedelta(days=14)
        try:
            rows, _count = self._get_client().query(
                "daily",
                fields=["ts_code"],
                start_date=mapping.date_to_vendor(start_d),
                end_date=mapping.date_to_vendor(end_d),
                limit=DAILY_PAGE_LIMIT,
            )
        except ProviderRequestError as e:
            logger.warning("axdata universe: daily 兜底查询失败: %s", e)
            return []
        symbols = {s for s in (mapping.to_symbol(r.get("ts_code")) for r in rows) if s}
        if symbols:
            logger.warning(
                "axdata universe: TSP 维表缺失, 退化为 AxData daily 最近 14 天出现过的 %d 只代码",
                len(symbols),
            )
        return sorted(symbols)

    # ================================================================
    # minute / full_minute
    # ================================================================
    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """分钟K → canonical (北京墙钟 naive datetime, volume 手, amount 元)。

        覆盖起点 **2025-01-02** (上游硬限制)。早于该日或当日未 ingest 时如实返回空,
        **绝不伪造/填补** —— 调用方据空帧在数据状态处标注覆盖起点。

        非流式入口: 整帧返回 (单股补拉 / 设置页试拉)。批量历史同步请用
        `iter_minute`, 由源自己按「日 × 标的块」逐帧产出, 避免整表攒内存。
        """
        frames = [
            frame for frame in self.iter_minute(
                symbols, start_time=start_time, end_time=end_time,
                asset_type=asset_type, freq=freq, on_chunk_done=on_chunk_done,
            )
            if not frame.is_empty()
        ]
        if not frames:
            return mapping.empty_minute()
        return pl.concat(frames, how="diagonal_relaxed").sort(["symbol", "datetime"])

    def iter_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> Iterator[pl.DataFrame]:
        """分钟K 流式入口: 每个「日 × 标的块」请求完成即产出一帧。

        上游 `sync_and_persist_minute` 的持久化路径按帧落盘, 中途重启只丢当前帧,
        不会像整表攒齐那样全量归零。分批口径由源自己决定 (见 `MINUTE_SYMBOL_CHUNK`),
        宿主不再二次拆批。

        请求失败**必须上抛** `ProviderRequestError`: 历史同步要把该轮标记失败,
        不能当「无数据」静默跳过全市场。
        """
        if not symbols:
            return
        if freq != "1m":
            logger.warning("axdata minute 只提供 1m, freq=%s 请求原样返回空 (不做自定义聚合)", freq)
            if on_chunk_done is not None:
                on_chunk_done(0, 0)
            return

        end_dt = end_time or cn_now()
        start_dt = start_time or (end_dt - timedelta(days=self.minute_history_days))
        start_d, end_d = start_dt.date(), end_dt.date()
        if start_d > end_d:
            return
        if end_d < MINUTE_COVERAGE_START:
            logger.info(
                "axdata minute: 请求窗口 %s~%s 早于覆盖起点 %s, 如实返回空",
                start_d, end_d, MINUTE_COVERAGE_START,
            )
            return
        effective_start = max(start_d, MINUTE_COVERAGE_START)
        if effective_start != start_d:
            logger.info(
                "axdata minute: 窗口起点 %s 早于覆盖起点 %s, 实际取 %s~%s",
                start_d, MINUTE_COVERAGE_START, effective_start, end_d,
            )

        wanted = _unique_symbols(symbols)
        if not wanted:
            return

        days = [
            effective_start + timedelta(days=i)
            for i in range((end_d - effective_start).days + 1)
        ]
        chunks = list(_chunked(wanted, MINUTE_SYMBOL_CHUNK))
        total = len(days) * len(chunks)
        step = 0
        for day in days:
            for chunk in chunks:
                step += 1
                rows = self._query_minute(chunk, day, day)
                if on_chunk_done is not None:
                    on_chunk_done(step, total)
                if not rows:
                    continue
                frame = mapping.minute_from_rows(rows, asset_type=asset_type, source=self.name)
                if not frame.is_empty():
                    yield frame

    def get_intraday_batch(self, symbols: list[str] | None = None) -> pl.DataFrame:
        """`full_minute` 修复轮: 当日全市场分钟 (AxData 只读已入库数据, 当日依赖 ingest)。

        AxData 的 minute 是**盘后入库**, 因此当日 `15:05` 前通常为空 —— 如实返回空,
        由调用方按空轮处理 (不得伪造)。窗口固定为「今天」, 避免跨分区污染。
        """
        day = cn_today()
        target = _unique_symbols(symbols) if symbols else self._equity_universe()
        if not target:
            logger.warning("axdata full_minute: universe 为空, 本轮空手而归")
            return mapping.empty_minute()
        if day < MINUTE_COVERAGE_START:
            return mapping.empty_minute()

        chunks = list(_chunked(target, MINUTE_SYMBOL_CHUNK))
        frames: list[pl.DataFrame] = []
        for chunk in chunks:
            rows = self._query_minute(chunk, day, day)
            if not rows:
                continue
            frame = mapping.minute_from_rows(rows, asset_type="stock", source=self.name)
            if not frame.is_empty():
                frames.append(frame)
        if not frames:
            logger.warning(
                "axdata full_minute: %s 当日无分钟数据 (AxData 尚未 ingest? 覆盖起点 %s), 如实返回空",
                day, MINUTE_COVERAGE_START,
            )
            return mapping.empty_minute()
        out = pl.concat(frames, how="diagonal_relaxed").sort(["symbol", "datetime"])
        logger.info(
            "provider=axdata table=full_minute date=%s symbols=%d rows=%d",
            day, out["symbol"].n_unique(), out.height,
        )
        return out

    def _query_minute(self, symbols: list[str], win_start: date, win_end: date) -> list[dict[str, Any]]:
        """查 `minute` 表 (盘后 ingest 的正式表)。

        注意: AxData 另有 `minute_live` (盘中快照聚合表), 但其股票池
        **刻意排除 ETF/LOF** (`apps/api/intraday_routes._stock_pool`: 「分钟线
        只聚股票, ETF 有自己的分表」), 且只保留当日。因此本插件**不消费**
        `minute_live`:
        - 用它会让 ETF/LOF 当日分钟恒空 (实测 510300.SH 当日 0 行);
        - 且它缺 13:00 那根 (241 vs 正式表 242), 口径与正式表不一致。

        当日分钟的真实来源仍是 TSP 本地 live 表 (`kline_minute_live` /
        `kline_etf_minute_live`), 由 intraday_persist 落盘, 与本插件无关。
        """
        rows: list[dict[str, Any]] = []
        for page in self._get_client().query_paged(
            "minute",
            fields=_MINUTE_FIELDS,
            filters={"ts_code": symbols},
            start_date=mapping.date_to_vendor(win_start),
            end_date=mapping.date_to_vendor(win_end),
            page_limit=DAILY_PAGE_LIMIT,
        ):
            rows.extend(page)
        return rows

    # ================================================================
    # adj_factor
    # ================================================================
    def get_adj_factors(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """除权因子 → `symbol/trade_date/ex_factor` + 事件明细列 (**单事件比值**)。

        口径 = fuyao 插件: 除权除息事件 + 除权日前收盘 + 交易所参考价公式
        `(P - D + AR·AP) / (1 + S + AR)` (参考价 half-up 保留 2 位后再算比值)。
        全量对拍 41,145 条事件, 41,120 条 (99.94%) 与现有 fuyao 因子差异 < 1e-12。

        为什么不用 AxData 现成的两个复权接口 (都实测过, 都会污染数据):
        - `stock_adj_factor_lgdb`: 因子只有 3 位小数, 且 **98/99 条配股事件被写成
          `mult=1.0`** (LGDB 复权表漏配股) → 92 只股票复权价错;
        - `stock_adj_factor_tdx`: 日频前复权因子反推的单事件倍数差 1e-4~1e-2,
          远超 `_merge_adj_factor_store` 的 1e-9 变化阈值 → 每次同步都误判「因子
          变了」并触发全市场 enriched 重算。

        ETF: 事件源不含基金 (实测 510050.SH 返 0 行) → 空手而归, 由上层回退原源
        (与 fuyao 对 ETF 的行为一致, `kline_sync` 会据此回退 TickFlow)。
        """
        if not symbols or asset_type != "stock":
            return mapping.empty_adj_factor()

        wanted = _unique_symbols(symbols)
        if not wanted:
            logger.warning("axdata adj_factor: %d 个入参标的无法归一成 symbol, 本轮空手而归", len(symbols))
            return mapping.empty_adj_factor()

        events = self._fetch_adj_events(wanted, start_time, end_time, on_chunk_done=on_chunk_done)
        if events.is_empty():
            logger.info(
                "provider=axdata table=adj_factor window=%s~%s rows=0 (窗口内无除权事件)",
                start_time.date() if start_time else None,
                end_time.date() if end_time else None,
            )
            return mapping.empty_adj_factor()

        closes = self._read_local_closes(sorted(events["symbol"].unique().to_list()))
        frame = mapping.adj_factor_from_frame(events, closes)
        if frame.is_empty():
            logger.warning("axdata adj_factor: %d 个事件均无法推导因子 (前收盘缺失)", events.height)
            return frame
        logger.info(
            "provider=axdata table=adj_factor window=%s~%s symbols=%d events=%d rows=%d",
            start_time.date() if start_time else None,
            end_time.date() if end_time else None,
            frame["symbol"].n_unique(), events.height, frame.height,
        )
        return frame

    def _fetch_adj_events(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        *,
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """拉除权除息事件, 合并后按窗口过滤。失败**抛错** (历史通道硬失败)。

        主源 = `stock_adj_factor_fuyao`: 同花顺全市场 dump, 一次请求拿全市场
        (实测 57,677 条 1.5s, 本地按 release 缓存后 0.4s), 单位已是每股口径且
        含配股。`code` 只是可选过滤, 因此不需要分批。

        回退 = `stock_capital_changes_tdx`: 仅当主源抛错 (未配置同花顺 key /
        AxData 版本过旧无此接口) 时使用; 该表**漏配股**, 回退时必须告警, 让
        「因子少了一条」可追溯。
        """
        client = self._get_client()
        try:
            rows = client.request_interface(
                _ADJ_EVENT_INTERFACE,
                params={"code": symbols, "include_future": False},
            )
            events = mapping.adj_events_from_fuyao_rows(rows)
            if on_chunk_done is not None:
                on_chunk_done(1, 1)
        except ProviderRequestError as e:
            logger.warning(
                "axdata adj_factor: %s 不可用 (%s), 回退 %s —— 该表漏配股, 本轮因子可能偏少",
                _ADJ_EVENT_INTERFACE, e, _ADJ_EVENT_FALLBACK_INTERFACE,
            )
            events = self._fetch_adj_events_tdx(symbols, on_chunk_done=on_chunk_done)
        if events.is_empty():
            return events
        if start_time is not None:
            events = events.filter(pl.col("trade_date") >= start_time.date())
        if end_time is not None:
            events = events.filter(pl.col("trade_date") <= end_time.date())
        return events

    def _fetch_adj_events_tdx(
        self,
        symbols: list[str],
        *,
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """TDX 除权除息事件回退通道 (按批拉取)。单批失败**抛错**。"""
        client = self._get_client()
        chunks = list(_chunked(symbols, ADJ_EVENT_BATCH))
        frames: list[pl.DataFrame] = []
        for index, chunk in enumerate(chunks, 1):
            rows = client.request_interface(
                _ADJ_EVENT_FALLBACK_INTERFACE,
                params={"code": chunk, "category": _ADJ_EVENT_CATEGORY},
            )
            if on_chunk_done is not None:
                on_chunk_done(index, len(chunks))
            frame = mapping.adj_events_from_rows(rows)
            if not frame.is_empty():
                frames.append(frame)
        if not frames:
            return mapping.adj_events_from_rows([])
        return (
            pl.concat(frames, how="diagonal_relaxed")
            .group_by("symbol", "trade_date")
            .agg(
                pl.col("dividend").sum(),
                pl.col("bonus").sum(),
                pl.col("allot").sum(),
                pl.col("allot_price").max(),
            )
            .sort(["symbol", "trade_date"])
        )

    def _read_local_closes(self, symbols: list[str]) -> pl.DataFrame:
        """本地 `kline_daily` → `symbol/date/close` (只投影 3 列, 标的下推)。

        前收盘**取本地原始日K, 不用 AxData `daily` 表** —— 实测两条硬证据
        (2026-11-09, 全量对拍 41,223 条 fuyao 计算行):
        1. AxData `daily` 有**停牌期空洞**: `000825.SZ` 2018-04-16 ~ 2018-09-14
           整段缺失, 除权日 2018-07-10 只能回看到 2017-06-30 的收盘, 因子
           1.0584 而 TSP 是 1.0417 (前收盘 6.00);
        2. AxData `daily` 的 `ts_code` 有**代码复用错配**: `302132.SZ` 2014 年的
           收盘是 5.6 元档 (重组前旧标的), TSP 本地是 17.22 元。
        逐位一致率因此只有 98.7% (40,626/41,153); 换成本地 K 线后 99.95%
        (41,161/41,181), 且与 `kline_sync._merge_adj_factor_store` 的下游
        enriched 计算同源。

        扫描方式: 一次 `scan_parquet` 投影 3 列 + 按标的下推过滤, 全市场
        1,570 万行 2.6s; 不用逐只查询 (5 千余次 IO 会拖到分钟级)。
        """
        from app.config import settings

        root = settings.data_dir / "kline_daily"
        if not symbols or not root.is_dir():
            return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64})
        files = _local_daily_files(root)
        if not files:
            return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64})
        try:
            return (
                pl.scan_parquet(files, extra_columns="ignore")
                .select("symbol", "date", "close")
                .filter(pl.col("symbol").is_in(symbols))
                .collect()
            )
        except Exception as e:  # noqa: BLE001 —— 本地库不可读时如实空手而归
            logger.warning("axdata adj_factor: 读取本地 kline_daily 失败: %s", e)
            return pl.DataFrame(schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64})

    # ================================================================
    # depth5
    # ================================================================
    def get_depth_batch(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        """五档盘口 → `{symbol: {bid_prices, bid_volumes, ask_prices, ask_volumes, timestamp}}`。

        源端 `stock_order_book_tdx` 每标的每档一行, 量单位**手** (实测 `000001.SZ`
        买一 2177 与 TSP 现有 tdxquant 一致) → 直接透传, 不做换算。

        失败语义对齐 `depth_service._call_depth_batch`: 单批失败只影响该批 (记
        WARNING 并继续), 绝不抛给调用方 —— 五档是轮询热路径, 抛错会打断连板梯队
        刷新; 整轮全空时上层按「本轮无盘口」处理。
        """
        wanted = _unique_symbols(symbols)
        if not wanted:
            return {}
        out: dict[str, dict[str, Any]] = {}
        failed = 0
        batches = list(_chunked(wanted, DEPTH_BATCH))
        for index, batch in enumerate(batches, 1):
            try:
                rows = self._get_client().request_interface(
                    _DEPTH_INTERFACE, params={"code": batch},
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata depth5 第 %d/%d 批失败 (%d 只): %s", index, len(batches), len(batch), e)
                continue
            out.update(mapping.depth_from_rows(rows))
        if not out:
            logger.warning("axdata depth5: 全部 %d 批无盘口数据 (失败 %d 批)", len(batches), failed)
        elif failed:
            logger.warning("axdata depth5: %d/%d 批失败, 本轮返回 %d 只", failed, len(batches), len(out))
        else:
            logger.debug("axdata depth5: 请求 %d 只, 返回 %d 只", len(wanted), len(out))
        return out

    # ================================================================
    # financial
    # ================================================================
    def get_financials(
        self,
        table: str,
        symbols: list[str],
        latest_only: bool = True,
    ) -> pl.DataFrame:
        """财务表 → canonical 列 (`symbol/period_end/announce_date/指标`)。

        表来源 (逐项实测, 均以 600519.SH 2026Q3 与 TSP 现有值对拍):
        | table | AxData 接口 | 口径 |
        | --- | --- | --- |
        | `metrics` | `stock_financial_indicators_fuyao` | 单码单期, 官方 23 指标; roe=24.47 逐位吻合 |
        | `income` | `stock_financial_income_fuyao` | 单码多期, 金额单位元 |
        | `balance_sheet` | `stock_financial_statement_tdx` | 单码多期; **无公告日** (null) |
        | `cash_flow` | `stock_financial_report_sina` | 中文长表, 只取声明的 5 个项目 |
        | `shares` | `stock_share_change_cninfo` | 股本单位**万股** → 转股 |

        明确失败抛 `ProviderRequestError` (历史通道), 但**单标的失败不整轮丢弃**:
        财务是全市场逐只同步, 一只失败不该让另外 5,000 只白跑 —— 记 WARNING 继续,
        与 fuyao 插件同策略。
        """
        if not symbols:
            return pl.DataFrame()
        handler = {
            "metrics": self._financial_metrics,
            "income": self._financial_income,
            "balance_sheet": self._financial_balance,
            "cash_flow": self._financial_cashflow,
            "shares": self._financial_shares,
        }.get(table)
        if handler is None:
            logger.info("axdata financial: 未知表 %s, 返回空 (由调用方跳过)", table)
            return pl.DataFrame()
        return handler(symbols, latest_only=latest_only)

    def _financial_income(self, symbols: list[str], *, latest_only: bool) -> pl.DataFrame:
        limit = 1 if latest_only else FIN_HISTORY_PERIODS
        frames: list[pl.DataFrame] = []
        failed = 0
        for index, symbol in enumerate(_unique_symbols(symbols)):
            if index:
                time.sleep(FIN_INTERVAL_S)
            try:
                rows = self._get_client().request_interface(
                    _FIN_INCOME_INTERFACE,
                    params={"code": symbol, "period": "quarterly", "limit": limit},
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata income %s 失败: %s", symbol, e)
                continue
            frame = mapping.income_from_rows(rows)
            if not frame.is_empty():
                frames.append(frame)
        self._log_financial_result("income", symbols, frames, failed)
        return self._concat_financial(frames)

    def _financial_balance(self, symbols: list[str], *, latest_only: bool) -> pl.DataFrame:
        frames: list[pl.DataFrame] = []
        failed = 0
        for index, symbol in enumerate(_unique_symbols(symbols)):
            if index:
                time.sleep(FIN_INTERVAL_S)
            try:
                rows = self._get_client().request_interface(
                    _FIN_BALANCE_INTERFACE, params={"code": symbol},
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata balance_sheet %s 失败: %s", symbol, e)
                continue
            frame = mapping.balance_from_rows(rows)
            if frame.is_empty():
                continue
            if latest_only:
                frame = frame.sort("period_end").tail(1)
            else:
                frame = frame.sort("period_end").tail(FIN_HISTORY_PERIODS)
            frames.append(frame)
        self._log_financial_result("balance_sheet", symbols, frames, failed)
        return self._concat_financial(frames)

    def _financial_cashflow(self, symbols: list[str], *, latest_only: bool) -> pl.DataFrame:
        limit = 1 if latest_only else FIN_HISTORY_PERIODS
        frames: list[pl.DataFrame] = []
        failed = 0
        for index, symbol in enumerate(_unique_symbols(symbols)):
            if index:
                time.sleep(FIN_INTERVAL_S)
            try:
                rows = self._get_client().request_interface(
                    _FIN_CASHFLOW_INTERFACE,
                    params={
                        "stock": symbol,
                        "symbol": "现金流量表",
                        "limit": limit,
                        "item_limit": 2000,
                    },
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata cash_flow %s 失败: %s", symbol, e)
                continue
            frame = mapping.cashflow_from_rows(rows)
            if not frame.is_empty():
                frames.append(frame)
        self._log_financial_result("cash_flow", symbols, frames, failed)
        return self._concat_financial(frames)

    def _financial_shares(self, symbols: list[str], *, latest_only: bool) -> pl.DataFrame:
        frames: list[pl.DataFrame] = []
        failed = 0
        for index, symbol in enumerate(_unique_symbols(symbols)):
            if index:
                time.sleep(FIN_INTERVAL_S)
            try:
                rows = self._get_client().request_interface(
                    _SHARES_INTERFACE, params={"code": symbol},
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata shares %s 失败: %s", symbol, e)
                continue
            frame = mapping.shares_from_rows(rows)
            if frame.is_empty():
                continue
            frames.append(frame.sort("period_end").tail(1) if latest_only else frame)
        self._log_financial_result("shares", symbols, frames, failed)
        return self._concat_financial(frames)

    def _financial_metrics(self, symbols: list[str], *, latest_only: bool) -> pl.DataFrame:
        """指标表: 官方接口按「单码单期」查, 报告期由利润表最新一期反查。

        与 fuyao 插件同一策略 (`_financial_metrics`): 先用 `income` limit=1 拿到
        最新 `fiscal_year/fiscal_period`, 拼成 `yyyy-N` 再查指标。这样不会出现
        「指标期与利润表期不一致」的错配。

        `bps` 由估值快照 `pb_mrq` 与最新价反推 (与 fuyao 一致), 但估值接口失败
        只影响 bps 列, 不致命。
        """
        wanted = _unique_symbols(symbols)
        if not wanted:
            return pl.DataFrame()
        bps_by_symbol = self._derive_bps(wanted)
        records: list[dict[str, Any]] = []
        failed = 0
        for index, symbol in enumerate(wanted):
            if index:
                time.sleep(FIN_INTERVAL_S)
            try:
                income_rows = self._get_client().request_interface(
                    _FIN_INCOME_INTERFACE,
                    params={"code": symbol, "period": "quarterly", "limit": 1},
                )
            except ProviderRequestError as e:
                failed += 1
                logger.warning("axdata metrics %s 反查报告期失败: %s", symbol, e)
                continue
            if not income_rows:
                continue
            latest = income_rows[0]
            report = _report_period(latest.get("fiscal_year"), latest.get("fiscal_period"))
            if report is None:
                logger.debug("axdata metrics %s: 报告期无法归一 (year=%s period=%s), 跳过",
                             symbol, latest.get("fiscal_year"), latest.get("fiscal_period"))
                continue
            try:
                rows = self._get_client().request_interface(
                    _FIN_INDICATORS_INTERFACE, params={"code": symbol, "report": report},
                )
            except ProviderRequestError as e:
                # 未披露期上游返回 5003 → 该标的本期无指标, 不是失败
                logger.debug("axdata metrics %s %s 无指标: %s", symbol, report, e)
                continue
            record = mapping.metrics_from_rows(
                rows,
                symbol=symbol,
                period_end=mapping.to_date(latest.get("period_end")).isoformat()
                if mapping.to_date(latest.get("period_end")) else None,
                announce_date=mapping.to_date(latest.get("report_date")).isoformat()
                if mapping.to_date(latest.get("report_date")) else None,
                eps_basic=mapping.norm_amount(latest.get("basic_eps")),
                bps=bps_by_symbol.get(symbol),
            )
            if record is not None:
                records.append(record)
        if failed:
            logger.warning("axdata metrics: %d/%d 只反查报告期失败", failed, len(wanted))
        if not records:
            logger.warning("axdata metrics: %d 只标的均无指标", len(wanted))
            return pl.DataFrame()
        logger.info("provider=axdata table=metrics symbols=%d rows=%d", len(wanted), len(records))
        # 稀疏指标 (仅个别行业有值) 前 N 行可能全空 → 全量扫描推断, 否则 append 失败
        return pl.DataFrame(records, infer_schema_length=None)

    def _derive_bps(self, symbols: list[str]) -> dict[str, float]:
        """bps = 最新价 / pb_mrq (与 fuyao `_derive_bps` 同口径同源)。失败只丢 bps。

        取两份快照相除: `stock_valuations_fuyao` 给 `pb_mrq`, 行情快照给
        `last_price`。缺任一侧的标的留空 (不造 0)。两个端点都限 100 码/请求,
        因此按 `_VALUATION_BATCH` 分批 —— 旧实现只取 `symbols[:100]`, 全市场
        覆盖率仅 1.7%。
        """
        wanted = _unique_symbols(symbols)
        if not wanted:
            return {}
        client = self._get_client()
        pb: dict[str, float] = {}
        price: dict[str, float] = {}
        first = True
        for start in range(0, len(wanted), _VALUATION_BATCH):
            batch = wanted[start : start + _VALUATION_BATCH]
            for interface, store, field in (
                (_VALUATION_INTERFACE, pb, "pb_mrq"),
                (_REALTIME_INTERFACE, price, "last_price"),
            ):
                if not first:
                    # 全市场 ≈ 59 批 × 2 接口 = 118 请求; 与 fuyao 同量级节流,
                    # 否则财务同步一开就撞上游限频 (旧实现只 1 个请求, 无此问题)。
                    time.sleep(FIN_INTERVAL_S)
                first = False
                try:
                    rows = client.request_interface(interface, params={"code": batch})
                except ProviderRequestError as e:
                    logger.info(
                        "axdata metrics: %s 快照不可用 (%d 只), 该批 bps 留空: %s",
                        interface, len(batch), e,
                    )
                    continue
                for row in rows:
                    symbol = mapping.to_symbol(row.get("instrument_id"))
                    value = _as_float(row.get(field))
                    if symbol and value is not None and value > 0:
                        store[symbol] = value
        out = {
            symbol: bps
            for symbol in wanted
            if symbol in pb
            and symbol in price
            and (bps := mapping.derive_bps(pb[symbol], price[symbol])) is not None
        }
        if len(out) < len(wanted):
            logger.info(
                "axdata metrics: bps 覆盖 %d/%d (缺 %d 只, 多为停牌/无估值)",
                len(out), len(wanted), len(wanted) - len(out),
            )
        return out

    @staticmethod
    def _log_financial_result(
        table: str, symbols: list[str], frames: list[pl.DataFrame], failed: int
    ) -> None:
        if failed:
            logger.warning("axdata %s: %d/%d 只标的失败", table, failed, len(symbols))
        if not frames:
            logger.warning("axdata %s: %d 只标的均无数据", table, len(symbols))

    @staticmethod
    def _concat_financial(frames: list[pl.DataFrame]) -> pl.DataFrame:
        """合并多标的帧: 稀疏列 (行业特有指标) 前 N 行可能全空 → 全量推断 schema。"""
        if not frames:
            return pl.DataFrame()
        if len(frames) == 1:
            return frames[0]
        return pl.concat(frames, how="diagonal_relaxed")

    # ================================================================
    # 设置页试拉
    # ================================================================
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        """设置页「试拉」: 返回行数/列名/前 5 行, 失败把原因带出 (不抛)。"""
        syms = [s for s in (symbols or []) if s][:3]
        try:
            if dataset == "daily":
                target = syms or ["000001.SZ"]
                frame = self.get_daily(target, cn_now() - timedelta(days=30), cn_now())
            elif dataset == "adj_factor":
                target = syms or ["600519.SH"]
                frame = self.get_adj_factors(
                    target, cn_now() - timedelta(days=365 * 5), cn_now(),
                )
            elif dataset == "minute":
                target = syms or ["000001.SZ"]
                frame = self.get_minute(target, cn_now() - timedelta(days=1), cn_now())
            elif dataset == "full_minute":
                frame = self.get_intraday_batch(syms or None)
            elif dataset == "realtime":
                records = self.get_realtime_indices(syms) if syms else self.get_realtime()
                head = (records or [])[:5]
                return {
                    "provider": self.name,
                    "dataset": dataset,
                    "rows": len(records or []),
                    "columns": list(head[0].keys()) if head else [],
                    "preview": head,
                }
            elif dataset == "depth5":
                target = syms or ["600519.SH", "000001.SZ"]
                depths = self.get_depth_batch(target)
                preview = [{"symbol": symbol, **entry} for symbol, entry in list(depths.items())[:5]]
                return {
                    "provider": self.name,
                    "dataset": dataset,
                    "rows": len(depths),
                    "columns": [
                        "symbol", "bid_prices", "bid_volumes",
                        "ask_prices", "ask_volumes", "timestamp",
                    ],
                    "preview": preview,
                }
            elif dataset == "financial":
                target = syms or ["600519.SH"]
                table = "metrics"
                frame = self.get_financials(table, target, latest_only=True)
            else:
                return {
                    "provider": self.name,
                    "dataset": dataset,
                    "rows": 0,
                    "error": f"axdata 插件未接入 {dataset} 数据集 (自动回退原源)",
                }
        except ProviderRequestError as e:
            return {"provider": self.name, "dataset": dataset, "rows": 0, "error": str(e)}
        if frame.is_empty():
            return {
                "provider": self.name,
                "dataset": dataset,
                "rows": 0,
                "columns": frame.columns,
                "preview": [],
                "note": "源端返回空 (该标的/窗口无数据, 不是失败)",
            }
        head = frame.head(5).to_dicts()
        for row in head:  # date/datetime → ISO 字符串, 保证 JSON 可序列化
            for key, value in list(row.items()):
                if isinstance(value, (date, datetime)):
                    row[key] = value.isoformat()
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": frame.height,
            "columns": frame.columns,
            "preview": head,
        }


_QUARTER_OF_PERIOD = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4, "FY": 4}


def _report_period(fiscal_year: Any, fiscal_period: Any) -> str | None:
    """`(2026, "Q3")` → `"2026-3"` (扶摇指标接口的报告期写法)。

    AxData 的利润表给 `fiscal_period` 为 `Q1..Q4` / `FY`; 指标接口要 `yyyy-N`,
    N=1..4 依次对应一季报/中报/三季报/年报。`FY` 等价于第 4 期。
    """
    try:
        year_int = int(fiscal_year)
    except (TypeError, ValueError):
        return None
    quarter = _QUARTER_OF_PERIOD.get(str(fiscal_period or "").strip().upper())
    if quarter is None:
        return None
    return f"{year_int}-{quarter}"


def _daily_window_days(symbol_count: int) -> int:
    """日K 单窗口自然日跨度: 与标的数成反比, 保证每帧 ≤10 万行。

    全市场 (7,596 只) → 17 个自然日 (≈12 个交易日, 9.1 万行, 即设计取值);
    单标的最多放大到 1 年 (250 行), 把 36 年回填的请求数从 588 降到 36。
    放大后若仍触顶, `client.query_paged` 会自动切半, 不丢行。
    """
    count = max(1, int(symbol_count))
    fit = int(_DAILY_MAX_ROWS_PER_WINDOW / (count * _DAILY_ROWS_PER_SYMBOL_PER_DAY))
    return max(DAILY_WINDOW_DAYS, min(DAILY_WINDOW_DAYS_MAX, fit))


def _unique_symbols(symbols: list[str] | None) -> list[str]:
    """入参 symbol 归一 (经 mapping.to_symbol) 并去重排序; 无法归一的不猜。"""
    out: set[str] = set()
    for raw in symbols or []:
        symbol = mapping.to_symbol(raw)
        if symbol:
            out.add(symbol)
    return sorted(out)


def _date_windows(start: date, end: date, span_days: int) -> list[tuple[date, date]]:
    """把 [start, end] 切成 ≤span_days 自然日的连续窗口 (末窗可短)。"""
    windows: list[tuple[date, date]] = []
    cursor = start
    span = max(1, int(span_days))
    while cursor <= end:
        win_end = min(end, cursor + timedelta(days=span - 1))
        windows.append((cursor, win_end))
        cursor = win_end + timedelta(days=1)
    return windows


def _chunked(items: list[str], size: int) -> Iterator[list[str]]:
    step = max(1, int(size))
    for i in range(0, len(items), step):
        yield items[i:i + step]


def _as_float(value: Any) -> float | None:
    """快照字段 → float。非数值/缺失返回 None (不把字符串 'null' 当 0)。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "MINUTE_COVERAGE_START",
    "AxDataConfig",
    "AxDataProvider",
    "availability",
    "probe_api_key",
]
