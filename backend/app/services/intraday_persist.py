"""当日分时定期落盘 — gtimg 官方分钟K为主源, intraday_buffer 快照合成为兜底。

数据源优先级 (source 列标记, 2026-10-16 用户定稿):
1. gtimg mkline (官方 OHLC + 手口径, 原始价) + minute/query 额差分补 amount
   → source="gtimg"; 全市场 5580 只 × 2 请求, 并发控制 ~3-4 分钟/轮
2. gtimg 失败的标的 → intraday_buffer 快照合成 (近似口径) → source="intraday_buffer"
3. 都没有 → 不写

幂等: _write_minute_partition unique(symbol,datetime,keep=last) — 同一 5min tick 内
gtimg 数据自然覆盖上一轮 buffer 数据; source 列随行更新。
当日分区定稿原则: gtimg 落定后当日分区不再被 buffer 覆盖 (keep=last 顺序保证)。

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

# gtimg 并发: 5580 只 × 2 请求 / 20 线程 ≈ 3-4 分钟 (礼貌限速, 不打满)
_GTIMG_WORKERS = 20

_SOURCE_GTIMG = "gtimg"
_SOURCE_BUFFER = "intraday_buffer"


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
    """当日分钟K落盘: gtimg 官方主源 + buffer 快照兜底, 合并写 kline_minute 当日分区。

    repo: KlineRepository (取 store.data_dir 定位 kline_minute)
    quote_service: 含 intraday_buffer 实例 (dump_all 导出, 兜底源)
    force: True 时跳过连续竞价时段检查 (收盘收尾/手动触发用)。

    返回 {ok, date, source_stat, rows, symbols, written, skipped_reason}。
    """
    from app.services.kline_sync import _write_minute_partition

    buffer = getattr(quote_service, "intraday_buffer", None)

    if not force and not in_continuous_session():
        return {"ok": False, "skipped_reason": "not_in_session"}

    trade_date: date = cn_today()
    minute_dir = repo.store.data_dir / "kline_minute"

    # ── 主源: gtimg 全市场 ─────────────────────────────────────────
    # 标的池: buffer 已跟踪的 (盘中活跃) ∪ 无 buffer 时跳过 (冷启动由修复轮处理)
    symbols: list[str] = []
    if buffer is not None:
        symbols = list(buffer._bars.keys()) if hasattr(buffer, "_bars") else []

    gtimg_rows: list[dict] = []
    buffer_fallback: list[str] = []
    if symbols:
        ok_map, failed = _fetch_gtimg_rows(symbols)
        today_prefix = trade_date.isoformat()
        # 只落当日根: mkline 320根窗口会溢出到昨日午后, 昨日部分交由 LGDB 盘后官方数据
        # (幂等分区已写入过的不重复覆盖, 避免部分覆盖 LGDB 完整数据)
        for sym, rows in ok_map.items():
            gtimg_rows.extend(r for r in rows if r["datetime"].startswith(today_prefix))
        buffer_fallback = failed
        logger.info("gtimg 分钟拉取: ok=%d failed=%d", len(ok_map), len(failed))

    total_written = 0
    source_stat: dict[str, int] = {}

    # ① gtimg 主源落盘
    if gtimg_rows:
        df = _persist_schema_frame(gtimg_rows)
        written = _write_minute_partition(df, minute_dir)
        total_written += written
        source_stat[_SOURCE_GTIMG] = int(df.height)
        logger.info("gtimg 落盘: rows=%d symbols=%d written=%d",
                    df.height, df["symbol"].n_unique(), written)

    # ② 兜底: gtimg 失败标的用 buffer 快照合成
    if buffer is not None and buffer_fallback:
        buf_all = buffer.dump_all()
        if not buf_all.is_empty():
            buf_df = buf_all.filter(pl.col("symbol").is_in(buffer_fallback))
            if not buf_df.is_empty():
                df = buf_df.with_columns(
                    pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
                )
                written = _write_minute_partition(df, minute_dir)
                total_written += written
                source_stat[_SOURCE_BUFFER] = int(df.height)
                logger.info("buffer 兜底落盘: rows=%d symbols=%d written=%d",
                            df.height, buf_df["symbol"].n_unique(), written)

    if not source_stat:
        return {"ok": False, "skipped_reason": "no_data", "date": trade_date.isoformat()}

    return {
        "ok": True,
        "date": trade_date.isoformat(),
        "source_stat": source_stat,
        "written": total_written,
    }
