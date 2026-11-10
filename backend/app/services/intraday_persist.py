"""当日分时定期落盘 — gtimg 官方分钟K为主源, intraday_buffer 快照合成为兜底。

数据源优先级 (source 列标记, 2026-10-16 用户定稿):
1. gtimg mkline (官方 OHLC + 手口径, 原始价) + minute/query 额差分补 amount
   → source="gtimg"; 股票 5570 + ETF/LOF 1759, 40 线程 ≈ 4~5 分钟/轮
2. gtimg 失败的股票 → intraday_buffer 快照合成 (近似口径) → source="intraday_buffer"
3. 都没有 → 不写

**按资产分表 (2026-10-23 对齐上游原生口径)**
------------------------------------------
`kline_minute` / `kline_etf_minute` 的分离是**上游 v0.3.12 原生设计**，不是二开：
  - `repository.py::_minute_glob_for(asset_type)` — "ETF 分钟数据独立存储于 kline_etf_minute"
  - `repository.py::latest_minute_date` — `"kline_etf_minute" if asset_type == "etf" else ...`
  - 读取端点 `/api/kline/minute` 用 `resolve_asset_type()` 分流
故本模块必须分表写入，否则 ETF 分钟写进 stock 表后，读侧按 asset_type 查不到。

标的池来源不同:
  - 股票: `repo.get_instruments()` 全量维表（2026-10-26 起；**不依赖实时行情**）
  - ETF/LOF: `repo.get_etf_instruments()` 全量维表
ETF 无 buffer 兜底（buffer 不跟踪 ETF），gtimg 失败即跳过。

⚠️ 标的池与实时行情解耦（2026-10-26 事故）：
  原股票池取 `quote_service.intraday_buffer._bars`，而 buffer 由实时轮询喂数据 →
  实时行情一关，池子变空列表，股票段整段被跳过（当天 13:00 后 ETF 更新到 13:54，
  股票却停在 11:30）。取数链路 gtimg mkline 与实时行情无关，纯属实现耦合，已改。
  buffer 现在**只作 gtimg 失败时的兜底源**，不再决定拉哪些标的。

幂等: `_write_minute_partition` unique(symbol,datetime,keep="last") — 同一 5min tick 内
gtimg 数据自然覆盖上一轮 buffer 数据; source 列随行更新。
当日分区定稿原则: gtimg 落定后当日分区不再被 buffer 覆盖 (keep="last" 顺序保证)。

复权口径: gtimg 原始价落盘; 读取端走既有 minute_adjust 机制 (forward 投影)。
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import polars as pl

from app.market_time import cn_today, in_continuous_session

logger = logging.getLogger(__name__)

# 落盘间隔 (秒): 用户定稿 5 分钟
PERSIST_INTERVAL_SECONDS = 300

# gtimg 并发: 2026-10-23 由 20 提升到 40 —— ETF 并入后单轮标的从 5570 增至 7330 只。
# 实测 300 只/请求无异常、无限频；40 线程下 7330 只约 4~5 分钟/轮。
_GTIMG_WORKERS = 40

_SOURCE_GTIMG = "gtimg"
_SOURCE_BUFFER = "intraday_buffer"
# 当日日K 由分钟聚合而来, 次日由 daily_pipeline 的官方数据覆盖。
# 加 source 列是为了可追溯: 读取端 scan_parquet_compat 已设 extra_columns="ignore",
# 历史分区无此列时补 null, 不影响任何读取路径。
_SOURCE_GTIMG_AGG = "gtimg_agg"

# 分钟K 分表名（上游 v0.3.12 原生设计，非二开）:
#   repository._minute_glob_for / latest_minute_date 按 asset_type 选表,
#   读取端点 /api/kline/minute 用 resolve_asset_type() 分流。
# ETF 分钟若写进 kline_minute, 读侧按 asset_type="etf" 去 kline_etf_minute 查不到。
#
# 2026-11-07 起盘中只写 live 表：canonical 由盘后 LGDB 回补/官方同步发布，
# canonical 一旦有该日分区，读取端自动忽略 live，避免盘中快照覆盖正式数据。
_MINUTE_TABLE_STOCK = "kline_minute_live"
_MINUTE_TABLE_ETF = "kline_etf_minute_live"


def _persist_schema_frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )


def _aggregate_minute_to_daily(df: pl.DataFrame, trade_date) -> pl.DataFrame:
    """当日分钟K → 当日日K (8 列, 与 kline_etf_daily 既有 schema 严格一致)。

    为什么需要 (2026-10-23): ETF 当日日K 原本没有任何写入路径 ——
    `quote_service` 的 `flush_live_daily_asset("etf", ...)` 是死代码,
    因为 `etf_records` 从 fuyao 快照里筛 ETF, 而 fuyao 快照只含股票 (交集恒 0)。
    结果 `kline_etf_daily` 当日分区始终缺失, 页面上 ETF 日K 要等次日 LGDB 回补。

    口径 (实测 2026-10-22 与官方日K 对照, 1699 只):
      close  100% 完全一致
      open   99.3% / high 98.6% / low 99.9% / volume 99.9% 在 0.5% 误差内
    差异来源: 官方日K 含 09:25 集合竞价极值, 而分钟根从 09:30 起。

    覆盖策略: 次日 15:35 `daily_pipeline` 的 sync_and_persist_etf_daily 会重拉
    一年窗口并以 keep="last" 覆盖为官方口径 (见 _optimistic_upsert_partition)。
    故本函数产出的是"盘中可用、收盘近似、次日转正"的值。

    source 列: 标 `gtimg_agg`, 与官方数据区分。历史分区无此列时读取端补 null ——
    `parquet.py::scan_parquet_compat` 已设 `extra_columns="ignore"` /
    `missing_columns="insert"`, 且 DuckDB 视图用 `union_by_name=true`, 两者都容忍列差异。

    amount 只累加 volume>0 的行 (2026-11-10 修)。
    根因在 `gtimg_minute.fetch_minute_amounts` 的累计额差分 (回退被当成重置,
    整日累计额落到单根); 该处已修, 这里是第二道防线: 分钟行若出现
    `volume=0 且 amount>0`, 该 amount 必然不是这一分钟的成交额
    (2026-11-06 实测 120 条 / 86 只 / 合计 21.1 亿元), 累加进来会把日K
    金额放大到两个数量级。过滤后日K amount 与 TDX 独立源差 <1%。
    """
    if df.is_empty():
        return pl.DataFrame()
    agg = df.group_by("symbol").agg([
        pl.col("open").sort_by("datetime").first().alias("open"),
        pl.col("high").max().alias("high"),
        pl.col("low").min().alias("low"),
        pl.col("close").sort_by("datetime").last().alias("close"),
        pl.col("volume").sum().alias("volume"),
        # 只累加有成交量的分钟: volume=0 的行 amount 不可信 (见 docstring)。
        pl.when(pl.col("volume") > 0)
        .then(pl.col("amount"))
        .otherwise(0.0)
        .sum()
        .alias("amount"),
    ])
    return agg.with_columns(
        pl.lit(trade_date).cast(pl.Date).alias("date"),
        pl.lit(_SOURCE_GTIMG_AGG).alias("source"),
    ).select(
        ["symbol", "date", "open", "high", "low", "close", "volume", "amount", "source"]
    ).sort("symbol")


# ETF enriched 存储列 (12 列; 不含 turnover_rate/consecutive_*,
# 因为 ETF 走 instruments=None 路径, 那三列在 ETF 上恒为 null/0, 已于 2026-10-23 删除)
_ETF_ENRICHED_COLS = [
    "symbol", "date", "open", "high", "low", "close", "volume", "amount",
    "raw_close", "raw_high", "raw_low", "quote_ts",
]

# enriched 计算所需的 warmup 自然日 (与 index_sync 的 150 天一致, 覆盖 ma60 等长周期)
_ENRICHED_WARMUP_DAYS = 150


def _build_etf_enriched_daily(
    repo, trade_date, today_daily: pl.DataFrame | None = None,
) -> pl.DataFrame | None:
    """当日 ETF 日K → enriched 当日分区 (12 列, 与 kline_etf_enriched 既有 schema 一致)。

    为什么需要: 读取端点 `/api/kline/daily` 对 ETF 走 `get_etf_daily`,
    而它实际扫的是 **kline_etf_enriched** (见 `_scan_etf_daily_symbol` →
    `_etf_enriched_glob`), 不是 kline_etf_daily。只写 raw 日K 页面依然读不到。

    口径: 与 index_sync 的 ETF 分支一致 —— `compute_enriched(hist, factors=None,
    instruments=None)`。不传 instruments 是刻意的: 避免给 ETF 套用 A股涨跌停/连板逻辑。
    factors=None 表示不复权 (ETF 无独立复权表; 读取端走 minute_adjust/daily adjust 投影)。

    成本: 全量 2062 只 × 151 分区 ≈ 0.6s, 5 分钟 tick 一次可接受。
    """
    from app.indicators.pipeline import compute_enriched

    base = repo.store.data_dir / "kline_etf_daily"
    live_base = repo.store.data_dir / "kline_etf_daily_live"
    # 取最近 _ENRICHED_WARMUP_DAYS 个分区做 warmup (ma60 等长周期指标需要)
    frames: list[pl.DataFrame] = []
    # live 先、当日聚其次、canonical 最后；keep="last" 让 canonical 同日胜出。
    for root in (live_base,):
        if not root.is_dir():
            continue
        dirs = sorted(p for p in root.glob("date=*") if p.is_dir())[-_ENRICHED_WARMUP_DAYS:]
        for d in dirs:
            part = d / "part.parquet"
            if not part.exists():
                continue
            try:
                frames.append(pl.read_parquet(part))
            except Exception:  # noqa: BLE001 — 单个坏分区不阻断
                continue
    if today_daily is not None and not today_daily.is_empty():
        frames.append(today_daily)
    if base.is_dir():
        dirs = sorted(p for p in base.glob("date=*") if p.is_dir())[-_ENRICHED_WARMUP_DAYS:]
        for d in dirs:
            part = d / "part.parquet"
            if not part.exists():
                continue
            try:
                frames.append(pl.read_parquet(part))
            except Exception:  # noqa: BLE001 — 单个坏分区不阻断
                continue
    if not frames:
        return None
    hist = pl.concat(frames, how="diagonal_relaxed").unique(
        subset=["symbol", "date"], keep="last",
    )
    enr = compute_enriched(hist, factors=None, instruments=None)
    # quote_ts: 盘中快照时间戳(ms)。compute_enriched 不产出该列, 由写入方补。
    import time as _time
    enr = enr.with_columns(pl.lit(int(_time.time() * 1000)).cast(pl.Int64).alias("quote_ts"))
    out = enr.filter(pl.col("date") == trade_date)
    if out.is_empty():
        return None
    keep = [c for c in _ETF_ENRICHED_COLS if c in out.columns]
    return out.select(keep).sort("symbol")


def _fetch_gtimg_rows(symbols: list[str]) -> tuple[dict[str, list[dict]], list[str]]:
    """并发拉 gtimg 分钟K。返回 (成功 {symbol: rows}, 失败 symbols)。"""
    from app.services.gtimg_minute import fetch_minute_bars_with_amount

    ok: dict[str, list[dict]] = {}
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=_GTIMG_WORKERS) as pool:
        futs = {pool.submit(fetch_minute_bars_with_amount, s): s for s in symbols}
        for fut in as_completed(futs):
            sym = futs[fut]
            try:
                rows = fut.result()
            except Exception as e:  # noqa: BLE001
                logger.debug("gtimg fetch %s error: %s", sym, e)
                failed.append(sym)
                continue
            if rows:
                ok[sym] = rows
            else:
                failed.append(sym)
    return ok, failed


def persist_buffer_snapshot(repo, quote_service, *, force: bool = False) -> dict:
    """当日分钟K落盘: 股票 + ETF 双池, gtimg 官方主源, 按资产分表写。

    - 股票   → `kline_minute`      (标的池取 instruments 维表; buffer 仅作 gtimg 失败兜底)
    - ETF/LOF → `kline_etf_minute`  (上游原生分表; buffer 不跟踪 ETF, 无兜底)

    repo: KlineRepository (取 store.data_dir 定位两表, 取 stock/ETF 维表)
    quote_service: 含 intraday_buffer 实例 (dump_all 导出, 仅股票兜底源;
                   实时行情关闭时该缓冲为空, 兜底段自动跳过)
    force: True 时跳过连续竞价时段检查 (收盘收尾/手动触发用)。

    返回 {ok, date, source_stat, written, symbols, reclassified, skipped_reason}。
    """
    from app.services.kline_sync import _write_minute_partition

    buffer = getattr(quote_service, "intraday_buffer", None)

    if not force and not in_continuous_session():
        return {"ok": False, "skipped_reason": "not_in_session"}

    trade_date: date = cn_today()
    today_prefix = trade_date.isoformat()
    stock_dir = repo.store.data_dir / _MINUTE_TABLE_STOCK
    etf_dir = repo.store.data_dir / _MINUTE_TABLE_ETF

    # ── 标的池 ────────────────────────────────────────────────────
    # 股票: **全量 instruments 维表**, 不依赖 intraday_buffer。
    #
    # 2026-10-26 修: 原实现取 `buffer._bars.keys()`, 而 buffer 由 quote_service
    # 实时轮询喂数据 —— 实时行情一关, 池子就是空列表, 股票段整段被跳过
    # (当天 13:00 后 ETF 正常更新到 13:54, 股票却停在 11:30, 就是这个原因)。
    # 但取数链路 (gtimg mkline) 与实时行情毫无关系, 纯属实现耦合, 故改为
    # 与 ETF 段同口径: 直接从维表取全量。代价是多拉少量停牌标的 (~353 只 /
    # 5568 ≈ 6%), 换来「落盘不随实时开关变化」的可预测行为。
    stock_symbols: list[str] = []
    try:
        stock_inst = repo.get_instruments()
        if not stock_inst.is_empty() and "symbol" in stock_inst.columns:
            stock_symbols = stock_inst["symbol"].cast(pl.Utf8).to_list()
    except Exception as e:  # noqa: BLE001 — 维表异常不阻断 ETF 落盘
        logger.warning("股票维表读取失败, 本轮跳过股票分钟: %s", e)

    # ETF/LOF: 全量维表 (同样不依赖 buffer)
    etf_symbols: list[str] = []
    etf_set: set[str] = set()
    try:
        etf_inst = repo.get_etf_instruments()
        if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
            etf_symbols = etf_inst["symbol"].cast(pl.Utf8).to_list()
            etf_set = set(etf_symbols)
    except Exception as e:  # noqa: BLE001 — ETF 维表异常不阻断股票落盘
        logger.warning("ETF 维表读取失败, 本轮跳过 ETF 分钟: %s", e)

    # 防重: 维表间若出现重叠 (理论上 instruments 不含 ETF), 剔除以避免写错表
    reclassified = [s for s in stock_symbols if s in etf_set]
    if reclassified:
        logger.warning("股票池中出现 %d 只 ETF, 已剔除 (避免写错表)", len(reclassified))
        stock_symbols = [s for s in stock_symbols if s not in etf_set]

    def _fetch(symbols: list[str], label: str) -> tuple[list[dict], list[str]]:
        """拉取并只保留当日根。返回 (当日行, 失败标的)。"""
        if not symbols:
            return [], []
        ok_map, failed = _fetch_gtimg_rows(symbols)
        rows: list[dict] = []
        # 只落当日根: mkline 320 根窗口会溢出到昨日午后, 昨日部分交由 LGDB 盘后官方数据
        for _sym, rs in ok_map.items():
            rows.extend(r for r in rs if r["datetime"].startswith(today_prefix))
        logger.info("gtimg %s 分钟拉取: ok=%d failed=%d 当日根=%d",
                    label, len(ok_map), len(failed), len(rows))
        # 失败清单必须落日志：日K由分钟聚合而来，失败标的当天就没有行，
        # 只记计数的话事后无法回答「缺哪几只」，也就无法定向重试。
        # 见 docs/data-remediation-plan-2026-11-05.md R3。
        if failed:
            preview = ", ".join(failed[:50])
            logger.warning("gtimg %s 失败标的 %d 只: %s%s", label, len(failed), preview,
                           " …" if len(failed) > 50 else "")
        return rows, failed

    total_written = 0
    source_stat: dict[str, int] = {}

    # ── ① 股票: gtimg 主源 → kline_minute ─────────────────────────
    stock_rows, stock_failed = _fetch(stock_symbols, "股票")
    if stock_rows:
        df = _persist_schema_frame(stock_rows)
        written = _write_minute_partition(df, stock_dir, writer="minute_pipeline")
        total_written += written
        source_stat[_SOURCE_GTIMG] = int(df.height)
        logger.info("股票 gtimg 落盘: rows=%d symbols=%d written=%d",
                    df.height, df["symbol"].n_unique(), written)

    # ── ② 股票兜底: buffer 快照合成 → kline_minute ────────────────
    # 仅在实时行情开启 (buffer 有数据) 时生效; 实时关闭时 buffer 为空,
    # dump_all() 返回空表, 本段自然跳过 (不再依赖缓冲池是否被喂过)。
    if buffer is not None and stock_failed:
        buf_all = buffer.dump_all()
        if not buf_all.is_empty():
            buf_df = buf_all.filter(pl.col("symbol").is_in(stock_failed))
            if not buf_df.is_empty():
                df = buf_df.with_columns(
                    pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
                )
                written = _write_minute_partition(
                    df, stock_dir, writer="minute_pipeline"
                )
                total_written += written
                source_stat[_SOURCE_BUFFER] = int(df.height)
                logger.info("股票 buffer 兜底落盘: rows=%d symbols=%d written=%d",
                            df.height, buf_df["symbol"].n_unique(), written)

    # ── ③ ETF/LOF: gtimg 主源 → kline_etf_minute (上游原生分表) ───
    # 无 buffer 兜底: intraday_buffer 只累积股票, ETF 失败即跳过本轮, 不清空旧分区。
    etf_rows, etf_failed = _fetch(etf_symbols, "ETF")
    if etf_rows:
        df = _persist_schema_frame(etf_rows)
        written = _write_minute_partition(df, etf_dir, writer="minute_pipeline")
        total_written += written
        source_stat[f"etf:{_SOURCE_GTIMG}"] = int(df.height)
        logger.info("ETF gtimg 落盘: rows=%d symbols=%d written=%d failed=%d",
                    df.height, df["symbol"].n_unique(), written, len(etf_failed))

        # ── ④ 当日分钟聚合 → kline_etf_daily_live 当日分区 ─────────
        # ETF 当日日K 原本无写入路径 (quote_service 的 etf 分支是死代码, 见
        # _aggregate_minute_to_daily docstring)。这里用已落盘的分钟数据聚合,
        # 让交易期间的 ETF 日K 与股票一样实时可用; 次日被 daily_pipeline 覆盖为官方口径。
        try:
            daily_df = _aggregate_minute_to_daily(df, trade_date)
            if not daily_df.is_empty():
                repo.append_live_daily_asset("etf", daily_df)
                source_stat["etf_daily_agg"] = int(daily_df.height)
                logger.info("ETF 当日日K聚合落 live: rows=%d symbols=%d (盘后由 daily_pipeline 发布 canonical)",
                            daily_df.height, daily_df["symbol"].n_unique())
                # 同步生成 enriched —— 读取端点扫的是 kline_etf_enriched, 只写 raw 页面读不到
                enr_df = _build_etf_enriched_daily(repo, trade_date, daily_df)
                if enr_df is not None and not enr_df.is_empty():
                    repo.append_live_enriched_asset("etf", enr_df)
                    source_stat["etf_enriched_agg"] = int(enr_df.height)
                    logger.info("ETF 当日 enriched 聚合落 live: rows=%d symbols=%d",
                                enr_df.height, enr_df["symbol"].n_unique())
        except Exception as e:  # noqa: BLE001 — 聚合失败不影响分钟主链路
            logger.warning("ETF 当日日K/enriched 聚合失败: %s", e)

    if not source_stat:
        return {
            "ok": False, "skipped_reason": "no_data", "date": today_prefix,
            "symbols": {"stock": len(stock_symbols), "etf": len(etf_symbols)},
            "reclassified": len(reclassified),
        }

    return {
        "ok": True,
        "date": today_prefix,
        "source_stat": source_stat,
        "written": total_written,
        "symbols": {"stock": len(stock_symbols), "etf": len(etf_symbols)},
        "reclassified": len(reclassified),
    }
