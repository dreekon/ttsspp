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
  - 股票: `quote_service.intraday_buffer._bars`（盘中活跃；buffer 只累积股票）
  - ETF/LOF: `repo.get_etf_instruments()` 全量（1759 只）
ETF 无 buffer 兜底（buffer 不跟踪 ETF），gtimg 失败即跳过。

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

# 分钟K 分表名（上游 v0.3.12 原生设计，非二开）:
#   repository._minute_glob_for / latest_minute_date 按 asset_type 选表,
#   读取端点 /api/kline/minute 用 resolve_asset_type() 分流。
# ETF 分钟若写进 kline_minute, 读侧按 asset_type="etf" 去 kline_etf_minute 查不到。
_MINUTE_TABLE_STOCK = "kline_minute"
_MINUTE_TABLE_ETF = "kline_etf_minute"


def _persist_schema_frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )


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

    - 股票   → `kline_minute`      (buffer 快照兜底生效)
    - ETF/LOF → `kline_etf_minute`  (上游原生分表; buffer 不跟踪 ETF, 无兜底)

    repo: KlineRepository (取 store.data_dir 定位两表, 取 ETF 维表)
    quote_service: 含 intraday_buffer 实例 (dump_all 导出, 仅股票兜底源)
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
    # 股票: buffer 已跟踪的标的 (盘中活跃; buffer 只累积股票)
    stock_symbols: list[str] = []
    if buffer is not None:
        stock_symbols = list(buffer._bars.keys()) if hasattr(buffer, "_bars") else []

    # ETF/LOF: 全量维表 (不依赖 buffer)
    etf_symbols: list[str] = []
    etf_set: set[str] = set()
    try:
        etf_inst = repo.get_etf_instruments()
        if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
            etf_symbols = etf_inst["symbol"].cast(pl.Utf8).to_list()
            etf_set = set(etf_symbols)
    except Exception as e:  # noqa: BLE001 — ETF 维表异常不阻断股票落盘
        logger.warning("ETF 维表读取失败, 本轮跳过 ETF 分钟: %s", e)

    # 防重: buffer 理论上不含 ETF, 若被写入则从股票池剔除, 否则会写错表
    reclassified = [s for s in stock_symbols if s in etf_set]
    if reclassified:
        logger.warning("buffer 中出现 %d 只 ETF, 已从股票池剔除 (避免写错表)", len(reclassified))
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
        return rows, failed

    total_written = 0
    source_stat: dict[str, int] = {}

    # ── ① 股票: gtimg 主源 → kline_minute ─────────────────────────
    stock_rows, stock_failed = _fetch(stock_symbols, "股票")
    if stock_rows:
        df = _persist_schema_frame(stock_rows)
        written = _write_minute_partition(df, stock_dir)
        total_written += written
        source_stat[_SOURCE_GTIMG] = int(df.height)
        logger.info("股票 gtimg 落盘: rows=%d symbols=%d written=%d",
                    df.height, df["symbol"].n_unique(), written)

    # ── ② 股票兜底: buffer 快照合成 → kline_minute ────────────────
    if buffer is not None and stock_failed:
        buf_all = buffer.dump_all()
        if not buf_all.is_empty():
            buf_df = buf_all.filter(pl.col("symbol").is_in(stock_failed))
            if not buf_df.is_empty():
                df = buf_df.with_columns(
                    pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
                )
                written = _write_minute_partition(df, stock_dir)
                total_written += written
                source_stat[_SOURCE_BUFFER] = int(df.height)
                logger.info("股票 buffer 兜底落盘: rows=%d symbols=%d written=%d",
                            df.height, buf_df["symbol"].n_unique(), written)

    # ── ③ ETF/LOF: gtimg 主源 → kline_etf_minute (上游原生分表) ───
    # 无 buffer 兜底: intraday_buffer 只累积股票, ETF 失败即跳过本轮, 不清空旧分区。
    etf_rows, etf_failed = _fetch(etf_symbols, "ETF")
    if etf_rows:
        df = _persist_schema_frame(etf_rows)
        written = _write_minute_partition(df, etf_dir)
        total_written += written
        source_stat[f"etf:{_SOURCE_GTIMG}"] = int(df.height)
        logger.info("ETF gtimg 落盘: rows=%d symbols=%d written=%d failed=%d",
                    df.height, df["symbol"].n_unique(), written, len(etf_failed))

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
