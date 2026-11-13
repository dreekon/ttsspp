"""指数 / ETF 数据同步服务。

标的列表优先用免费的 exchanges.get_instruments(type=index/etf) 拉取
(None/Free 档均可用,无需 quote.pool 权限);付费档可额外用
quotes.get_by_universes 作为补充来源。日K统一走 klines.batch。
"""
from __future__ import annotations

import gc
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import polars as pl

from app.indicators.pipeline import compute_enriched
from app.services import kline_sync, preferences
from app.services.daily_partition_audit import (
    partition_symbols,
    symbol_loss_tolerance,
)
from app.services.instrument_status import apply_instrument_status
from app.services.lgdb_endpoint import LGDB_URL as _LGDB_URL
from app.services.table_reader import (
    has_data,
    partition_day_names,
    read_table,
    recent_available_days,
)
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.client import get_client
from app.tickflow.rate_limits import chunked, min_batch, resolve_limit, sleep_between_batches
from app.tickflow.repository import (
    LIVE_DAILY_DIRNAME,
    LIVE_ENRICHED_DIRNAME,
    KlineRepository,
    partition_parquets,
)

logger = logging.getLogger(__name__)

# ETF 盘中聚合（gtimg 分钟）落盘位置；canonical 补齐时按这两个目录取差额。
ETF_LIVE_DAILY_TABLE = LIVE_DAILY_DIRNAME["etf"]
ETF_LIVE_ENRICHED_TABLE = LIVE_ENRICHED_DIRNAME["etf"]

# exchanges.get_instruments 查询的交易所(沪深京)
_EXCHANGES = ["SH", "SZ", "BJ"]

# 上游 exchanges.get_instruments(type=etf) 只返回纯 ETF, 不含 LOF/REIT 等基金码段。
# 这些码段的标的是 2026-10-23 手工并入 instruments_etf 的 (383 只), 上游不会返回;
# 若 save_etf_instruments 直接整表覆写, 它们会被冲掉 → resolve_asset_type 改判
# "stock" → LOF 日K/分钟K 去查 kline_daily/kline_minute (那里没有) → 回退 LGDB
# 拿到陈旧数据。故每次同步都要把这批码段补回去 (见 _preserve_fund_instruments)。
_FUND_SYMBOL_PREFIXES = (
    "160", "161", "162", "163", "164", "165", "166", "167", "168", "169",
    "180", "501", "502", "506", "508",
)

# 从 kline_etf_daily 推断基金码段标的时只扫最近若干分区: 实测最近 60 个分区
# 已覆盖全部 383 只 (0.05s), 全量 5265 分区要 3.2s 且结果相同。
_FUND_SCAN_PARTITIONS = 60

# LGDB 净值/日K 服务的 key 前缀与地址: 地址统一由 services/lgdb_endpoint 提供
# (2026-11-01 读服务迁到 NAS, 原直连地址已停服 -> 502)。


def _quotes_to_index_instruments(resp) -> pl.DataFrame:
    """将 TickFlow quotes 响应(get_by_universes)规范为指数 instruments。

    付费档(Starter+)的补充来源,免费档用不到。
    """
    if resp is None:
        return pl.DataFrame()

    if isinstance(resp, pl.DataFrame):
        df = resp
    elif hasattr(resp, "columns"):
        df = pl.from_pandas(resp.reset_index() if hasattr(resp, "reset_index") else resp)
    else:
        rows: list[dict] = []
        for q in resp or []:
            item = q if isinstance(q, dict) else {}
            ext = item.get("ext") or {}
            symbol = item.get("symbol")
            if not symbol:
                continue
            rows.append({
                "symbol": str(symbol),
                "name": ext.get("name") or item.get("name") or str(symbol),
            })
        df = pl.DataFrame(rows)

    if df.is_empty() or "symbol" not in df.columns:
        return pl.DataFrame()

    rename = {"ts_code": "symbol"}
    df = df.rename({k: v for k, v in rename.items() if k in df.columns})

    if "name" not in df.columns:
        if "ext" in df.columns:
            df = df.with_columns(pl.col("symbol").cast(pl.Utf8).alias("name"))
        else:
            df = df.with_columns(pl.col("symbol").cast(pl.Utf8).alias("name"))

    result = df.select([
        pl.col("symbol").cast(pl.Utf8),
        pl.col("name").cast(pl.Utf8),
    ]).with_columns([
        pl.col("symbol").str.split(".").list.first().alias("code"),
        pl.lit("index").alias("asset_type"),
    ])
    return result.unique(subset=["symbol"], keep="last").sort("symbol")


def _fetch_instruments_by_type(instrument_type: str, asset_type_label: str) -> pl.DataFrame:
    """用免费的 exchanges.get_instruments 拉取指定类型的标的列表。

    None/Free 档均可使用(标的信息查询免费开放)。
    instrument_type: 'index' / 'etf'
    asset_type_label: 写入 instruments 表的 asset_type 标记('index' / 'etf')
    """
    tf = get_client()
    rows: list[dict] = []
    for ex in _EXCHANGES:
        try:
            items = tf.exchanges.get_instruments(ex, instrument_type=instrument_type)
            for it in items or []:
                item = it if isinstance(it, dict) else {}
                symbol = item.get("symbol")
                if not symbol:
                    continue
                rows.append({
                    "symbol": str(symbol),
                    "name": item.get("name") or str(symbol),
                })
        except Exception as e:  # noqa: BLE001
            logger.warning("get_instruments(%s, type=%s) failed: %s", ex, instrument_type, e)

    if not rows:
        return pl.DataFrame()

    return (
        pl.DataFrame(rows)
        .with_columns([
            pl.col("symbol").str.split(".").list.first().alias("code"),
            pl.lit(asset_type_label).alias("asset_type"),
        ])
        .unique(subset=["symbol"], keep="last")
        .sort("symbol")
    )


def _is_fund_symbol(symbol: str) -> bool:
    """是否属于上游 ETF 列表不覆盖的基金码段 (LOF / REIT 等)。"""
    return str(symbol)[:3] in _FUND_SYMBOL_PREFIXES


def _fund_symbols_from_axdata() -> dict[str, str]:
    """从 AxData 维表取基金码段标的 → {symbol: name}。软失败返回 {}。

    为什么需要这一路
    ----------------
    `_fund_symbols_from_repo()` 只能从「现有维表」和「kline_etf_daily 分区」
    两处找回基金码段。若某只 LOF 从来没进过维表、日K 也从未落过盘, 就形成了
    自锁: 不在维表 → 不进补回名单 → 更不会进维表。2026-11-10 实测
    `164606.SZ` / `164902.SZ` 正是这种情况 (它们在 AxData 有正常成交,
    但 TSP 侧两张表都查不到)。

    过滤条件 (2026-11-10 实测校准)
    -------------------------------
    - `asset_type in (etf, fund)`: AxData 把 LOF 标成 `fund`, 纯 ETF 标 `etf`;
    - `listing_status == "listed"`: 排掉 17 只已退市;
    - `name` 非空: AxData 里「无名称」与「近 3 个月无成交」完全重合 (59/59),
      这些是停牌/已终止的壳记录, 补进维表只会污染。

    按基金码段前缀过滤, 与 `_is_fund_symbol` 同一口径; 纯 ETF 由上游列表负责,
    这里只补上游不返回的部分。
    """
    try:
        from app.plugins.axdata import client as axdata_client

        client = axdata_client.build_client()
        try:
            rows, _count = client.query(
                "stock_basic_exchange",
                fields=["instrument_id", "asset_type", "listing_status", "name"],
                limit=axdata_client.PAGE_LIMIT_MAX,
            )
        finally:
            client.close()
    except Exception as e:  # noqa: BLE001 — AxData 不可用时退回原有两路来源
        logger.warning("AxData 维表查询失败, 本轮不补基金码段: %s", e)
        return {}

    found: dict[str, str] = {}
    for row in rows or []:
        symbol = str(row.get("instrument_id") or "").strip()
        if not symbol or not _is_fund_symbol(symbol):
            continue
        if str(row.get("asset_type") or "") not in ("etf", "fund"):
            continue
        if str(row.get("listing_status") or "") != "listed":
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        found[symbol] = name
    if found:
        logger.info("AxData 维表提供 %d 只基金码段标的", len(found))
    return found


def _fund_symbols_from_repo(repo: KlineRepository) -> list[str]:
    """现有维表 + kline_etf_daily 近期分区里出现过的基金码段标的。

    两处都扫: 维表保留「当前已知」, 日K 分区找回「刚被冲掉但数据还在」。
    TSP 从未见过的品种由 `_fund_symbols_from_axdata` 单独补 (需要它带名称)。
    只读, 任一失败都软返回空 (缺了只是这次不补, 不会写坏数据)。
    """
    found: set[str] = set()
    try:
        existing = repo.get_etf_instruments()
        if not existing.is_empty() and "symbol" in existing.columns:
            found |= {
                s for s in existing["symbol"].cast(pl.Utf8).to_list()
                if _is_fund_symbol(s)
            }
    except Exception as e:  # noqa: BLE001
        logger.warning("读取现有 ETF 维表失败, 本轮不补基金码段: %s", e)

    try:
        data_dir = Path(repo.store.data_dir)
        for day in recent_available_days(
            "kline_etf_daily", _FUND_SCAN_PARTITIONS, data_dir=data_dir
        ):
            frame = read_table(
                "kline_etf_daily", day, day, phase="canonical",
                columns=["symbol"], data_dir=data_dir,
            )
            for s in frame.get_column("symbol").to_list():
                if _is_fund_symbol(s):
                    found.add(s)
    except Exception as e:  # noqa: BLE001
        logger.warning("扫描 kline_etf_daily 失败, 本轮仅用现有维表补基金码段: %s", e)

    return sorted(found)


def _fetch_fund_names(symbols: list[str]) -> dict[str, str]:
    """从 LGDB 日K 取基金码段的名称 → {symbol: name}。

    instruments_etf 的 name 是必需列 (前端名称解析依赖), 而 LGDB 日K 行的
    `name` 字段只有直连 .15:7899 才返回 (走桥 3021 不返回)。取不到的保持
    symbol 兜底, 不编造名称。
    """
    if not symbols:
        return {}
    import httpx

    names: dict[str, str] = {}
    try:
        with httpx.Client(timeout=10.0) as client:
            for symbol in symbols:
                code = symbol.split(".")[0]
                name = None
                # 1) 最近几个交易日的精确 key (最快)
                for day in _recent_trading_days(3):
                    try:
                        resp = client.get(
                            _LGDB_URL,
                            params={"cmd": "get", "t": f"日k:{code}:{day}", "json": 1},
                        )
                        row = resp.json() if resp.status_code == 200 else None
                        if isinstance(row, dict) and row.get("name"):
                            name = row["name"]
                            break
                    except Exception:  # noqa: BLE001
                        continue
                # 2) 停牌/退市标的当日无 key: 取该标的最新一条
                if not name:
                    try:
                        resp = client.get(
                            _LGDB_URL,
                            params={"cmd": "vals", "t": f"日k:{code}:*", "json": 1, "num": "-1"},
                        )
                        rows = resp.json() if resp.status_code == 200 else None
                        if isinstance(rows, list) and rows and rows[-1].get("name"):
                            name = rows[-1]["name"]
                    except Exception:  # noqa: BLE001
                        pass
                if name:
                    names[symbol] = name
    except Exception as e:  # noqa: BLE001
        logger.warning("LGDB 基金名称拉取失败 (名称回退为代码): %s", e)
    return names


def _recent_trading_days(count: int) -> list[str]:
    """最近 count 个交易日 (YYYYMMDD), 优先取权威日历, 日历不可用时退化为跳周末。

    这只用于 LGDB key 探测, 命不中就换下一个, 多试一天成本 0.01s 级 —— 所以
    退化路径是可以接受的。但**节假日撞上是真实损失**: 2026 年跳周末会把 19 个
    节假日当交易日 (春节 5 天/国庆 5 天等), 长假期里连续多天探测全部落空。
    有日历表时直接用日历, 没有才走旧的近似。
    """
    from datetime import date, timedelta

    from app.services import trading_calendar

    today = date.today()
    data_dir = Path(__file__).resolve().parents[3] / "data"  # backend/app/services/x.py -> repo/data
    days = trading_calendar.trading_days(
        today - timedelta(days=count * 3 + 10), today, data_dir
    )
    if len(days) >= count:
        return [d.strftime("%Y%m%d") for d in days[-count:]]

    out: list[str] = []
    day = today
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.strftime("%Y%m%d"))
        day -= timedelta(days=1)
    return out


def _preserve_fund_instruments(
    repo: KlineRepository, upstream: pl.DataFrame
) -> pl.DataFrame:
    """把上游 ETF 列表不覆盖的基金码段标的重并回维表, 再交给 save 覆写。

    这是 `sync_etf_instruments` / `sync_index_instruments` 的固定收尾:
    上游列表只含纯 ETF, 整表覆写会冲掉 2026-10-23 并入的 383 只 LOF/REIT。
    """
    if upstream.is_empty() or "symbol" not in upstream.columns:
        return upstream

    upstream_symbols = set(upstream["symbol"].cast(pl.Utf8).to_list())
    # AxData 维表是第三路来源: 只查一次, 符号和名称都从这里拿, 避免为同一批
    # 代码再打一次 LGDB (见 `_fund_symbols_from_axdata` 的自锁说明)。
    axdata_funds = _fund_symbols_from_axdata()
    candidates = set(_fund_symbols_from_repo(repo)) | set(axdata_funds)
    missing = sorted(s for s in candidates if s not in upstream_symbols)
    if not missing:
        return upstream

    # 名称优先沿用现有维表 (已有中文名), 缺失的再从 LGDB 补
    existing_names: dict[str, str] = {}
    try:
        existing = repo.get_etf_instruments()
        if not existing.is_empty() and {"symbol", "name"} <= set(existing.columns):
            for row in existing.filter(pl.col("symbol").is_in(missing)).iter_rows(named=True):
                if row.get("name") and row["name"] != row["symbol"]:
                    existing_names[row["symbol"]] = row["name"]
    except Exception:  # noqa: BLE001
        pass

    # 名称优先级: 现有维表 (中文名最准) > AxData 维表 > LGDB > symbol 兜底
    axdata_names = {s: axdata_funds[s] for s in missing if s in axdata_funds}
    need_names = [s for s in missing if s not in existing_names and s not in axdata_names]
    fetched = _fetch_fund_names(need_names) if need_names else {}
    names = {**fetched, **axdata_names, **existing_names}

    restored = pl.DataFrame({
        "symbol": missing,
        "name": [names.get(s) or s for s in missing],
        "code": [s.split(".")[0] for s in missing],
        "asset_type": ["etf"] * len(missing),
    })
    merged = pl.concat([upstream, restored], how="diagonal_relaxed")
    merged = merged.unique(subset=["symbol"], keep="last").sort("symbol")
    logger.info(
        "ETF 维表补回基金码段 %d 只 (上游 %d 只, 合并后 %d 只; 名称: AxData %d / LGDB %d)",
        len(missing), upstream.height, merged.height, len(axdata_names), len(fetched),
    )
    return merged


def sync_index_instruments(
    repo: KlineRepository,
    pull_index: bool = True,
    pull_etf: bool = True,
) -> int:
    """同步指数 / ETF 标的维表,返回标的总数。

    新版物理分开保存: 指数写 instruments_index, ETF 写 instruments_etf。
    读取层仍兼容旧版 instruments_index 中 asset_type='etf' 的历史数据。
    """
    index_parts: list[pl.DataFrame] = []
    etf_parts: list[pl.DataFrame] = []

    # 1) 免费通道:按开关分别拉 index / etf
    if pull_index:
        index_df = _fetch_instruments_by_type("index", "index")
        if not index_df.is_empty():
            index_parts.append(index_df)
    if pull_etf:
        etf_df = _fetch_instruments_by_type("etf", "etf")
        if not etf_df.is_empty():
            etf_parts.append(etf_df)

    # 2) 付费补充:Starter+ 用 get_by_universes 补指数(仅当开启指数拉取)
    if pull_index:
        capset = None
        try:
            from app.tickflow import policy
            capset = policy.detect_capabilities(force=False)
        except Exception:  # noqa: BLE001
            pass
        if capset is not None and capset.has(Cap.QUOTE_POOL):
            tf = get_client()
            for kwargs in (
                {"universes": ["CN_Index"]},
                {"universes": ["CN_Index"], "as_dataframe": False},
            ):
                try:
                    resp = tf.quotes.get_by_universes(**kwargs)
                    if resp is not None and len(resp) > 0:
                        sup = _quotes_to_index_instruments(resp)
                        if not sup.is_empty():
                            index_parts.append(sup)
                        break
                except Exception as e:  # noqa: BLE001
                    logger.debug("CN_Index universe supplement failed: %s", e)

    total = 0
    if index_parts:
        index_inst = pl.concat(index_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not index_inst.is_empty():
            index_inst = apply_instrument_status(
                repo.store.data_dir,
                "index",
                index_inst,
                provider=preferences.get_daily_data_provider(),
            )
            repo.save_index_instruments(index_inst)
            total += index_inst.height
    if etf_parts:
        etf_inst = pl.concat(etf_parts, how="diagonal_relaxed").unique(subset=["symbol"], keep="last").sort("symbol")
        if not etf_inst.is_empty():
            etf_inst = _preserve_fund_instruments(repo, etf_inst)
            etf_inst = apply_instrument_status(repo.store.data_dir, "etf", etf_inst)
            repo.save_etf_instruments(etf_inst)
            total += etf_inst.height

    if total == 0:
        logger.warning("指数/ETF 标的列表为空(pull_index=%s, pull_etf=%s)", pull_index, pull_etf)
        return 0
    repo.refresh_index_views()
    logger.info("指数/ETF 标的同步完成: %d 只", total)
    return total


def sync_etf_instruments(repo: KlineRepository) -> int:
    """单独同步 ETF 标的维表(返回 ETF 数量)。

    上游列表只含纯 ETF, 保存前必须先补回基金码段 (LOF/REIT), 否则整表覆写
    会冲掉 2026-10-23 并入的 383 只 — 见 _preserve_fund_instruments。
    """
    etf_df = _fetch_instruments_by_type("etf", "etf")
    if etf_df.is_empty():
        return 0
    etf_df = _preserve_fund_instruments(repo, etf_df)
    etf_df = apply_instrument_status(repo.store.data_dir, "etf", etf_df)
    repo.save_etf_instruments(etf_df)
    repo.refresh_index_views()
    return etf_df.height


def _iter_custom_daily_frames(provider, symbols, asset_type, start_time, end_time, on_chunk_done):
    """自定义源日K帧迭代器: iter_daily 流式优先, 仅实现 get_daily 的源包装为单帧。

    asset_type 按内部契约传 "index"/"etf"; 只服务股票的源 (fuyao/tdxquant/amber
    对 asset_type≠stock 一律空手而归) 由此自然表达「不支持」, 由调用方回退。"""
    yield from kline_sync.iter_custom_daily_frames(
        provider, symbols, asset_type=asset_type, start_time=start_time,
        end_time=end_time, on_chunk_done=on_chunk_done,
    )


def _sync_custom_daily(
    repo: KlineRepository,
    symbols: list[str],
    *,
    asset_type: str,
    asset_label: str,
    start_time: datetime,
    end_time: datetime,
    on_chunk_done: Callable[[int, int], None] | None,
    persist_frame: Callable[[pl.DataFrame], int],
) -> int:
    """日K源为自定义 provider 时接管指数/ETF 日K同步 (#502)。

    与个股 sync_and_persist_daily_batch 同一路由语义, 路由判定在 TickFlow 能力
    检查之前 —— 纯自定义源部署 (未配置 TickFlow) 也能同步指数/ETF。

    返回 -1 表示「本次不由自定义源接管」, 调用方继续 TickFlow 原路径:
    - 日K源是 tickflow, 或该源未声明 daily 数据集;
    - 声明了但对该资产类型空手而归 —— 插件契约本就如此 (tdxquant 注释:
      "asset_type 仅接受 stock, 其余空手而归(上层回退)"), 告警后回退,
      与修复前行为一致, 不静默吞掉。

    persist_frame 接收一帧原始日K并完成 append_*_daily + enriched 落盘,
    返回行数 —— 指数/ETF 各自复用与 TickFlow 路径相同的落盘逻辑, 不另起一套。
    """
    provider_name = preferences.get_daily_data_provider()
    if provider_name == "tickflow":
        return -1
    from app.data_providers import custom as custom_sources
    if not custom_sources.provider_has_dataset(provider_name, "daily"):
        return -1

    provider = custom_sources.get_provider(provider_name)
    total_rows = 0
    for raw in _iter_custom_daily_frames(
        provider, symbols, asset_type, start_time, end_time, on_chunk_done,
    ):
        if raw is None or raw.is_empty():
            continue
        total_rows += persist_frame(raw)
        logger.info("%s daily synced (custom %s): +%d rows", asset_label, provider_name, raw.height)
        del raw
        gc.collect()
    if total_rows > 0:
        repo.refresh_index_views()
        return total_rows
    logger.warning(
        "自定义源 %s 未返回%s日K数据 (源仅服务股票时属预期), 本轮回退 TickFlow",
        provider_name, asset_label,
    )
    return -1


def sync_and_persist_index_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步指数/ETF 日K到独立 parquet,并计算 enriched。

    symbols_override 非空时,只拉这些代码(跳过 instruments 表),用于自定义范围。
    否则取 index_instruments 表全量(指数+ETF 合并存储)。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
        if not symbols:
            return 0
    else:
        instruments = repo.get_index_instruments()
        if instruments.is_empty():
            sync_index_instruments(repo, pull_index=True, pull_etf=False)
            instruments = repo.get_index_instruments()
        if not instruments.is_empty() and "asset_type" in instruments.columns:
            instruments = instruments.filter(pl.col("asset_type") != "etf")
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    def _persist_index_frame(raw: pl.DataFrame) -> int:
        repo.append_index_daily(raw, writer="index_pipeline")
        enriched = compute_enriched(raw, factors=None, instruments=None)
        repo.append_index_enriched(enriched, writer="index_pipeline")
        del enriched
        return raw.height

    # 自定义日K源优先接管指数日K (#502): 路由判定在 TickFlow 能力检查之前,
    # 纯自定义源部署 (未配置 TickFlow) 也能同步; 空手而归时回退下方 TickFlow 路径。
    custom_rows = _sync_custom_daily(
        repo, symbols,
        asset_type="index", asset_label="指数",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_index_frame,
    )
    if custom_rows >= 0:
        return custom_rows

    if not capset.has(Cap.KLINE_DAILY_BATCH):
        kline_sync._log_cap_unavailable("daily", "指数/ETF 日K同步")
        return 0
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)

    total_rows = 0
    chunks = chunked(symbols, batch_size)
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        raw = kline_sync.sync_daily_batch(
            chunk,
            count=count,
            batch_size=None,
            start_time=start_time,
            end_time=end_time,
        )
        if raw.is_empty():
            continue

        total_rows += _persist_index_frame(raw)
        logger.info("index/etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    repo.refresh_index_views()
    return total_rows


def _load_etf_factors(repo: KlineRepository) -> pl.DataFrame:
    factor_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
    if not factor_path.exists():
        return pl.DataFrame()
    try:
        return pl.read_parquet(factor_path)
    except Exception as e:  # noqa: BLE001
        logger.warning("ETF 复权因子读取失败: %s", e)
        return pl.DataFrame()


#: 除权拉取的强制回看天数。见 etf_adj_factor_window_start 的 "漏窗" 说明。
ETF_ADJ_LOOKBACK_DAYS = 30


def etf_adj_factor_window_start(
    adj_path, history_start: datetime, now: datetime | None = None
) -> datetime:
    """ETF 除权拉取窗口起点。

    本地还没有因子文件时与日K历史对齐 (调用方传入 today-365 或最早分区日),
    不要只拉最近 30 天: 拆分落在窗口外则全年日K都不复权。

    已有文件时从 max(最新事件日, now - ETF_ADJ_LOOKBACK_DAYS) 续拉。

    "从最新事件日续拉" 单独使用会**永久漏窗**: 若外部渠道 (LGDB 回补、
    数据修复工具、手工导入) 往本地因子表写入了比 TickFlow 更靠近今天的事件,
    最新事件日就被推到那天, 下一次 TickFlow 同步只拉那之后 —— 而它们之间
    真实发生、但本地还没记录的拆分, 从此再也不会被拉到 (除非手动跑全量)。
    强制回看 N 天让窗口始终覆盖最近一段时间, 代价只是重复拉取已被
    _merge_adj_factor_store 幂等去重的少量数据。
    """
    if not adj_path.exists():
        return history_start
    try:
        max_date = pl.scan_parquet(adj_path).select(pl.col("trade_date").max()).collect().item()
    except Exception as e:
        logger.warning("读取 ETF 除权因子最新日期失败, 回退日K历史起点: %s", e)
        return history_start
    if max_date is None:
        return history_start
    if isinstance(max_date, str):
        stored = datetime.combine(datetime.fromisoformat(max_date).date(), datetime.min.time())
    elif isinstance(max_date, datetime):
        stored = datetime.combine(max_date.date(), datetime.min.time())
    else:
        stored = datetime.combine(max_date, datetime.min.time())
    now = now or datetime.now()
    lookback_start = now - timedelta(days=ETF_ADJ_LOOKBACK_DAYS)
    if stored > lookback_start:
        # 最新事件日比回看起点还新, 直接用它没有回看保护, 取更早的回看起点
        return lookback_start
    return stored


def _load_local_etf_daily(repo: KlineRepository, symbols: list[str]) -> pl.DataFrame:
    """读本批 symbol 的完整本地 ETF 日K, 供前复权改写历史价。"""
    daily_dir = repo.store.data_dir / "kline_etf_daily"
    if not daily_dir.exists() or not any(daily_dir.glob("date=*")):
        return pl.DataFrame()
    from app.parquet import scan_daily_parquet
    try:
        return (
            scan_daily_parquet((daily_dir / "**" / "*.parquet").as_posix())
            .filter(pl.col("symbol").is_in(symbols))
            .collect()
        )
    except Exception as e:
        logger.warning("读取本地 ETF 日K失败: %s", e)
        return pl.DataFrame()


def sync_etf_adj_factor(
    symbols: list[str],
    repo: KlineRepository,
    capset: CapabilitySet,
    start_time: datetime | None = None,
    end_time: datetime | None = None,
    on_chunk_done=None,
) -> tuple[int, list[str]]:
    """同步 ETF 复权因子；失败由调用方降级为 warning。"""
    return kline_sync.sync_adj_factor(
        symbols,
        repo,
        capset,
        start_time=start_time,
        end_time=end_time,
        on_chunk_done=on_chunk_done,
        asset_type="etf",
    )


def _begin_etf_coverage_audit(repo: KlineRepository, chunks: list[list[str]]) -> None:
    """记录「本轮开始前 kline_etf_daily 各分区有哪些品种」。

    `append_etf_daily` 走 merge-upsert (只增不减), 理论上不会丢品种, 但 11-04 的
    分区确实从 2176 行变成 2109 行且丢了 source 列。只在刷新区间里比对才能分清
    「是这条路径写坏的」还是「别的路径写坏的」—— 不分清就只能靠猜。
    """
    table = "kline_etf_daily"
    base = repo.store.data_dir / table
    covering = {
        s for chunk in chunks for s in chunk
    }
    snapshot: dict[str, int] = {}
    if base.exists():
        for day in partition_day_names(table, data_dir=repo.store.data_dir):
            files = partition_parquets(base / f"date={day}")
            if not files:
                continue
            syms, _ = partition_symbols(files)
            if covering and not (set(syms) & covering):
                continue
            snapshot[day] = len(syms)
    repo._etf_audit_snapshot = snapshot  # type: ignore[attr-defined]
    logger.info(
        "etf coverage audit begin: %d 个受影响分区已基线 (本轮覆盖 %d 只)",
        len(snapshot), len(covering),
    )


def _end_etf_coverage_audit(repo: KlineRepository) -> None:
    """收尾比对: 本轮写完后哪些分区品种变少了, 逐条告警。"""
    snapshot: dict[str, int] = getattr(repo, "_etf_audit_snapshot", None) or {}
    repo._etf_audit_snapshot = None  # type: ignore[attr-defined]
    if not snapshot:
        return
    base = repo.store.data_dir / "kline_etf_daily"
    for day, before in sorted(snapshot.items()):
        # 读全部分区文件：本轮写入可能把分区从 part-stream 命名合并成 part.parquet,
        # 也可能反过来。只认 part.parquet 会把「合并前的品种」当成丢失。
        after = len(partition_symbols(partition_parquets(base / f"date={day}"))[0])
        deficit = before - after
        tolerance = symbol_loss_tolerance(before)
        if deficit > tolerance:
            logger.error(
                "etf coverage audit: %s 分区品种减少 %d 只 (%d → %d) —— "
                "append_etf_daily 是 merge 语义, 不应丢失; 检查是否有整分区覆写路径介入 "
                "(容差 %d)",
                day, deficit, before, after, tolerance,
            )
        elif deficit > 0:
            logger.warning(
                "etf coverage audit: %s 分区品种减少 %d 只 (%d → %d)",
                day, deficit, before, after,
            )


def sync_and_persist_etf_daily(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步 ETF 日K并补齐 live 独有品种。

    正式同步只覆盖日K源能给到的标的；axdata 的 daily 表不含 508 REIT /
    180 封闭基金（全市场仅 2/4 只，ETF 维表是 59/27），这些品种当天只在
    gtimg 分钟聚合（*_live）里有。少了它们 canonical 每天比前一交易日少
    约 80 只，自检判 symbol_regression 且重拉也补不回来。
    """
    written = _sync_and_persist_etf_daily_impl(
        repo, capset, count=count, start_date=start_date, end_date=end_date,
        symbols_override=symbols_override, on_chunk_done=on_chunk_done,
    )
    promoted = _promote_live_only_rows(repo)
    if promoted:
        repo.refresh_index_views()
        logger.info("ETF 日K live 补齐: 本轮补入 %d 行（日K源不覆盖的品种）", promoted)
    return written


def _promote_live_only_rows(repo: KlineRepository) -> int:
    """把 live 分区里 canonical 缺的品种补进 canonical（source=gtimg_agg）。

    只处理 canonical **已经存在且非空**的日期：canonical 没有该日分区时
    仍由正式同步创建整日官方日K，不用盘中聚合顶替。写入走 canonical 的
    merge-upsert（append_etf_daily / append_etf_enriched），只增不减，
    因此重复执行是幂等的。
    """
    data_dir = Path(repo.store.data_dir)
    live_root = data_dir / ETF_LIVE_DAILY_TABLE
    if not live_root.is_dir():
        return 0
    promoted = 0
    for day in partition_day_names(ETF_LIVE_DAILY_TABLE, data_dir=data_dir):
        if not has_data("kline_etf_daily", day, data_dir=data_dir):
            continue
        try:
            live = read_table(
                ETF_LIVE_DAILY_TABLE, day, day, phase="live", data_dir=data_dir
            )
            current = read_table(
                "kline_etf_daily", day, day, phase="canonical", data_dir=data_dir
            )
        except (OSError, pl.exceptions.PolarsError) as exc:
            logger.warning("ETF live 补齐跳过 date=%s: %s", day, exc)
            continue
        if live.is_empty() or current.is_empty() or "symbol" not in live.columns:
            continue
        missing = sorted(set(live["symbol"].to_list()) - set(current["symbol"].to_list()))
        if not missing:
            continue
        frame = live.filter(pl.col("symbol").is_in(missing))
        repo.append_etf_daily(frame, writer="etf_daily_pipeline")
        if has_data(ETF_LIVE_ENRICHED_TABLE, day, data_dir=data_dir):
            try:
                enriched = read_table(
                    ETF_LIVE_ENRICHED_TABLE, day, day, phase="live", data_dir=data_dir
                ).filter(pl.col("symbol").is_in(missing))
                repo.append_etf_enriched(enriched, writer="etf_daily_pipeline")
            except (OSError, pl.exceptions.PolarsError) as exc:
                logger.warning("ETF live enriched 补齐跳过 date=%s: %s", day, exc)
        promoted += frame.height
        logger.warning(
            "ETF live 补齐 date=%s: canonical 缺 %d 只（%s…）, 已按 source=gtimg_agg 并入",
            day, frame.height, ", ".join(missing[:5]),
        )
    return promoted


def _sync_and_persist_etf_daily_impl(
    repo: KlineRepository,
    capset: CapabilitySet,
    count: int | None = None,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    symbols_override: list[str] | None = None,
    on_chunk_done: Callable[[int, int], None] | None = None,
) -> int:
    """同步 ETF 日K到独立 kline_etf_* parquet,并计算 ETF enriched。
    on_chunk_done(current, total) 每个批次完成后回调。
    """
    if symbols_override:
        symbols = sorted(set(s for s in symbols_override if s))
    else:
        instruments = repo.get_etf_instruments()
        if instruments.is_empty():
            sync_etf_instruments(repo)
            instruments = repo.get_etf_instruments()
        if instruments.is_empty() or "symbol" not in instruments.columns:
            return 0
        symbols = sorted(set(instruments["symbol"].to_list()))
    if not symbols:
        return 0

    end_time = end_date or datetime.now()
    start_time = start_date or (end_time - timedelta(days=365))

    factors = _load_etf_factors(repo)

    # 本轮开始前给受影响分区拍基线: 写完后品种变少就告警。append_etf_daily 是
    # merge 语义、只增不减, 告警出现即说明有别的路径整分区覆写了 (2026-11-04 事故)。
    _begin_etf_coverage_audit(repo, [symbols])

    def _persist_etf_frame(raw: pl.DataFrame) -> int:
        frame_symbols = raw["symbol"].unique().to_list()
        repo.append_etf_daily(raw, writer="etf_daily_pipeline")
        batch_factors = (
            factors.filter(pl.col("symbol").is_in(frame_symbols))
            if not factors.is_empty() else factors
        )
        # 前复权 ratio = cum/total, 新除权事件会改写全部历史价。只用本次拉取
        # 窗口算 enriched 时, 拆分日前的分区停在未复权价, 日K 留下跳空。
        local = _load_local_etf_daily(repo, frame_symbols)
        hist = local if not local.is_empty() else raw
        # ETF 使用复权和通用技术指标; 不传 instruments, 避免套用 A股涨跌停/连板逻辑。
        enriched = compute_enriched(hist, factors=batch_factors, instruments=None)
        repo.append_etf_enriched(enriched, writer="etf_daily_pipeline")
        del enriched, local, hist
        return raw.height

    # 自定义日K源优先接管 ETF 日K (#502), 语义与上方指数分支一致
    custom_rows = _sync_custom_daily(
        repo, symbols,
        asset_type="etf", asset_label="ETF",
        start_time=start_time, end_time=end_time,
        on_chunk_done=on_chunk_done,
        persist_frame=_persist_etf_frame,
    )
    if custom_rows >= 0:
        return custom_rows

    if not capset.has(Cap.KLINE_DAILY_BATCH):
        kline_sync._log_cap_unavailable("daily", "ETF 日K同步")
        return 0
    limit = resolve_limit(capset, Cap.KLINE_DAILY_BATCH)
    batch_size = min_batch(preferences.get_index_daily_batch_size(), limit)

    total_rows = 0
    chunks = chunked(symbols, batch_size)
    for i, chunk in enumerate(chunks):
        sleep_between_batches(i, limit.rpm)
        raw = kline_sync.sync_daily_batch(
            chunk,
            count=count,
            batch_size=None,
            start_time=start_time,
            end_time=end_time,
        )
        if raw.is_empty():
            continue

        total_rows += _persist_etf_frame(raw)
        logger.info("etf daily synced: %d/%d chunks, +%d rows", i + 1, len(chunks), raw.height)
        if on_chunk_done:
            on_chunk_done(i + 1, len(chunks))
        del raw
        gc.collect()
    _end_etf_coverage_audit(repo)
    repo.refresh_index_views()
    return total_rows
