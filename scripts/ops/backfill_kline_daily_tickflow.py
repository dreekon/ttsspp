#!/usr/bin/env python3
"""把 TickFlow 日K回补进独立备查表 `kline_daily_tickflow`（2000-01-04 起）。

为什么单独一张表
----------------
现有三张权威日K（`kline_daily` / `kline_index_daily` / `kline_etf_daily`）都吃
axdata。axdata 有个已知口径问题：部分债券类指数的 `vol=0.0` 且 `vol_unit=null`，
TSP 的 norm_vol 无从换算 → volume 落成 null（见 `docs/known-gaps.yaml` 的
`index-bond-volume-null-2026-11-26`）。本表用 TickFlow 存一份全量镜像，作对比与
救急用。

**本表故意不登记进 `data_catalog`**：读侧不会自动路由到它，现有 pipeline /
enriched / regime / S10 一律不受影响。要用就显式指定表名。

口径
----
- 起点固定 2000-01-04（用户 2026-11-29 拍定的历史起点），早于它的 bar 丢弃。
- `volume` 单位是「手」，与 `kline_daily` 同口径（已实测 510300.SH 11-27 对齐）。
- 比权威日K多两列：`trade_time`（TickFlow 秒级时间）、`name`（标的名）。
- `quote_ts` 恒为 null —— TickFlow 只给历史收盘数据，没有盘中快照语义。

断点续跑
--------
每批完成后写 `data/user_data/tickflow_backfill_progress.json`；重跑时读进度跳过
已完成批次。`--restart` 忽略进度从头来。

用法
----
  python scripts/ops/backfill_kline_daily_tickflow.py --sample      # 5 只小样本
  python scripts/ops/backfill_kline_daily_tickflow.py               # 全量
  python scripts/ops/backfill_kline_daily_tickflow.py --assets etf  # 只做某类
  python scripts/ops/backfill_kline_daily_tickflow.py --restart     # 忽略进度
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import settings  # noqa: E402

DATA_DIR = ROOT / "data"
PROGRESS_FILE = DATA_DIR / "user_data" / "tickflow_backfill_progress.json"
TABLE = "kline_daily_tickflow"
OWNER = "tickflow_backfill"

#: 用户拍定的历史起点。早于它的 bar 一律丢弃（分区本就不该存在）。
HISTORY_START = date(2000, 1, 4)

#: 每批标的数与批间隔（free-api 限额 60 次/分 × 100 只/批 → 1 秒/批已留足余量）
BATCH_SIZE = 100
BATCH_INTERVAL_SEC = 1.2

#: 并发度。2026-11-29 实测（16 只股票/指数混合样本）：
#:   并发 3  → 7.6s，16/16 成功（单只约 0.47s）
#:   并发 8  → 40.1s，15/16 成功
#:   并发 16 → 10.6s，0/16 成功（free-api 直接限流全灭）
#: 所以**不是越高越快**，3 才是甜点；调高会触发限流反而变慢并记一堆 0 行。
MAX_WORKERS = 3

#: 小样本：覆盖指数 / 深成指 / 个股 / ETF / 已退市
SAMPLE_SYMBOLS = [
    "000001.SH",   # 上证指数
    "399001.SZ",   # 深证成指
    "600519.SH",   # 贵州茅台
    "510300.SH",   # 沪深300ETF
    "000003.SZ",   # 已退市（PT金田A）
]

#: 读取 TickFlow 时一次性要的行数上界。8773 是 000001.SH 的全量行数，
#: 给 20000 足够覆盖任何 A 股标的的完整历史（不会分页截断）。
FETCH_COUNT = 20000


def load_universe(assets: list[str]) -> dict[str, list[str]]:
    """按资产类别读维表取全量 symbol。

    ETF 剔除 `status=placeholder` —— 那 25 只是「认购款」占位码，源端无 bar
    （实测 512494.SH 在 TickFlow 返回 0 行）。股票不去重 status：已退市/停牌的
    历史日K同样是有效数据。
    """
    out: dict[str, list[str]] = {}
    if "stock" in assets:
        p = DATA_DIR / "instruments" / "instruments.parquet"
        out["stock"] = sorted(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
    if "index" in assets:
        p = DATA_DIR / "instruments_index" / "instruments_index.parquet"
        out["index"] = sorted(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
    if "etf" in assets:
        p = DATA_DIR / "instruments_etf" / "instruments_etf.parquet"
        df = pl.read_parquet(p, columns=["symbol", "status"])
        listed = df.filter(pl.col("status") != "placeholder")
        out["etf"] = sorted(listed["symbol"].to_list())
    return out


def fetch_one(client, symbol: str, *, attempts: int = 3) -> pl.DataFrame | None:
    """拉单只的全量日K，带重试，彻底失败返回 None。

    free-api 在大批量并发下会随机超时（实测并发 10 时约 30% 命中超时，重试
    即成功），所以**必须重试**——否则 0 行会被误判成「源端没有这只」。
    真实不存在的代码每次重试都返回 0 行，重试也不会变出数据，代价可忽略。
    """
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            raw = client.klines.get(symbol, period="1d", count=FETCH_COUNT,
                                    as_dataframe=True)
        except Exception as exc:  # noqa: BLE001 — 单票失败不能中断整批
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(2 * (attempt + 1))  # 线性退避 2s / 4s
                continue
            print(f"  [ERR] {symbol}: {type(exc).__name__}: {str(exc)[:100]}")
            return None
        if raw is None or len(raw) == 0:
            return None
        return pl.from_pandas(raw) if not isinstance(raw, pl.DataFrame) else raw
    return None


def to_contract(df: pl.DataFrame, symbol: str) -> pl.DataFrame:
    """TickFlow 原始帧 → `kline_daily_tickflow` 契约列。

    trade_date 是 'YYYY-MM-DD' 字符串，转 pl.Date；timestamp（毫秒）丢弃 ——
    trade_time 已带秒级时刻，毫秒对日K没有增量信息。
    """
    keep = ["trade_date", "open", "high", "low", "close", "volume", "amount",
            "trade_time", "name"]
    df = df.select([c for c in keep if c in df.columns])
    out = df.rename({"trade_date": "date"})
    out = out.with_columns([
        pl.col("date").cast(pl.Utf8).str.to_date("%Y-%m-%d", strict=False),
        pl.lit(symbol).alias("symbol"),
        pl.lit(None, dtype=pl.Int64).alias("quote_ts"),
    ])
    return out


def run(symbols: list[str], label: str, *, restart: bool) -> dict:
    from app.tickflow.client import get_client
    from app.tickflow.repository import DataStore, KlineRepository

    client = get_client()
    # defer_database=True: 本脚本只写分区，不需要 DuckDB 视图；避免在已有
    # 服务进程持有 DuckDB 时抢锁。
    repo = KlineRepository(DataStore(Path(settings.data_dir), defer_database=True))

    progress: dict = {"done_batches": [], "zero_row": [], "failed": [], "rows": 0}
    if PROGRESS_FILE.exists() and not restart:
        progress = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
        print(f"续跑：已完成 {len(progress['done_batches'])} 批，累计 {progress['rows']} 行")

    batches = [symbols[i:i + BATCH_SIZE] for i in range(0, len(symbols), BATCH_SIZE)]
    t0 = time.time()
    for idx, batch in enumerate(batches):
        bkey = f"{label}:{idx}"
        if bkey in progress["done_batches"]:
            continue
        frames: list[pl.DataFrame] = []
        missed: list[str] = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            results = list(ex.map(lambda s: fetch_one(client, s), batch))
        for sym, raw in zip(batch, results):
            if raw is None:
                missed.append(sym)
                continue
            frames.append(to_contract(raw, sym))

        if frames:
            merged = pl.concat(frames, how="diagonal")
            merged = merged.filter(pl.col("date") >= pl.lit(HISTORY_START))
            if not merged.is_empty():
                repo._write_daily_partition(merged, TABLE, writer=OWNER)
                progress["rows"] += merged.height

        progress["done_batches"].append(bkey)
        progress["zero_row"] = sorted(set(progress["zero_row"]) | set(missed))
        PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
        PROGRESS_FILE.write_text(
            json.dumps(progress, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        elapsed = time.time() - t0
        print(f"[{idx + 1}/{len(batches)}] {label} 本批 OK {len(frames)}/{len(batch)} "
              f"累计 {progress['rows']} 行 0行 {len(progress['zero_row'])} 只 "
              f"用时 {elapsed:.0f}s")
        time.sleep(BATCH_INTERVAL_SEC)

    return progress


def retry_zero_rows(label: str, progress: dict) -> dict:
    """对 `zero_row` 里的品种单独重拉（并发降到 3，重试 4 次）。

    大批量并发时 free-api 会随机超时，超时被记为「0 行」；不清洗的话这些品种
    会永久留在 zero_row 里，看起来像「源端没有这只」。降并发 + 多重试能把
    真·不存在（重试仍 0 行）和偶发超时区分开。
    """
    from app.tickflow.client import get_client
    from app.tickflow.repository import DataStore, KlineRepository

    pending = list(progress.get("zero_row") or [])
    if not pending:
        return progress
    print(f"\n重试 {len(pending)} 只 0 行品种（并发 3，重试 4 次）…")
    client = get_client()
    repo = KlineRepository(DataStore(Path(settings.data_dir), defer_database=True))

    still_zero: list[str] = []
    recovered = 0
    with ThreadPoolExecutor(max_workers=3) as ex:
        results = list(ex.map(lambda s: fetch_one(client, s, attempts=4), pending))
    frames: list[pl.DataFrame] = []
    for sym, raw in zip(pending, results):
        if raw is None:
            still_zero.append(sym)
            continue
        frames.append(to_contract(raw, sym))
        recovered += 1
    if frames:
        merged = pl.concat(frames, how="diagonal").filter(
            pl.col("date") >= pl.lit(HISTORY_START))
        if not merged.is_empty():
            repo._write_daily_partition(merged, TABLE, writer=OWNER)
            progress["rows"] += merged.height
    progress["zero_row"] = sorted(still_zero)
    PROGRESS_FILE.write_text(
        json.dumps(progress, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"重试补回 {recovered} 只，仍 0 行 {len(still_zero)} 只")
    return progress


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample", action="store_true", help="只跑 5 只小样本")
    ap.add_argument("--assets", default="stock,index,etf",
                    help="逗号分隔：stock,index,etf（默认全部）")
    ap.add_argument("--restart", action="store_true", help="忽略进度从头拉")
    ap.add_argument("--retry-zero", action="store_true",
                    help="只对进度文件里的 0 行品种重拉，不重跑已完成批次")
    args = ap.parse_args()

    if args.retry_zero:
        progress = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
        progress = retry_zero_rows("retry", progress)
        print(f"\n重试后：累计 {progress['rows']} 行，仍 0 行 "
              f"{len(progress['zero_row'])} 只")
        if progress["zero_row"]:
            print(f"仍 0 行：{progress['zero_row']}")
        return 0

    if args.sample:
        print(f"小样本模式：{len(SAMPLE_SYMBOLS)} 只")
        stats = run(SAMPLE_SYMBOLS, "sample", restart=True)
    else:
        assets = [a.strip() for a in args.assets.split(",") if a.strip()]
        universe = load_universe(assets)
        stats = None
        for label, syms in universe.items():
            print(f"== {label}: {len(syms)} 只")
            stats = run(syms, label, restart=args.restart)

    if stats:
        print(f"\n完成：累计 {stats['rows']} 行，"
              f"0 行 {len(stats['zero_row'])} 只，失败 {len(stats['failed'])} 只")
        if stats["zero_row"]:
            print(f"0 行样例：{stats['zero_row'][:20]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
