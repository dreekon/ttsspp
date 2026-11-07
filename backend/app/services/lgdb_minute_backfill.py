#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 分钟K 历史回补 -> TSP kline_minute 分区 (股 -> 手, ÷100)。

与既有 backfill_minute_from_lgdb.py 的关系
------------------------------------------
旧版按 (symbol, day) 单键逐只请求，一天要打 5000+ 次 HTTP，补 397 天不现实。
本版改用 LGDB 的**前缀通配**一次取回一只股票的一整段：

    cmd=vals&t=分钟k:000001:2025*        -> 该股 2025 全年所有分钟(实测 7.3MB/0.38s)
    cmd=vals&t=分钟k:000001:20261021*    -> 该股某一天所有分钟(实测 30KB/0.01s)

实测 LGDB 对前缀扫描没有限流，并发 32 也稳定，故本脚本以「股票为并发单位、
按天落分区」的方式跑。

数据契约 (2026-10-21 实测确认)
------------------------------
LGDB 分钟k 记录: {code, date(YYYYMMDDHHMMSS), open, close, high, low,
                  volume(股), amount(元)}
TSP  kline_minute: symbol, datetime, open, close, high, low,
                   volume(手), amount, source
    - volume 单位: LGDB=股, TSP=手, 恒定 ÷100
    - amount 两者一致(元)
    - symbol: 裸码 -> 000001.SZ / 600000.SH / 920xxx.BJ
    - source: 标记 'lgdb'，便于与盘中 gtimg tick 区分

幂等
----
按 (symbol, datetime) 去重；若分区已存在，先读旧数据再合并，
keep='last'（本次 lgdb 写入的数据优先）。已存在的官方 gtimg 行不会丢
symbol/datetime，只会被同键覆盖——因此建议对**缺口日期**运行。

用法
----
    python lgdb_minute_backfill.py --start 2025-01-02 --end 2026-08-23
    python lgdb_minute_backfill.py --dates 2026-08-20,2026-08-21
    python lgdb_minute_backfill.py --start 2025-01-02 --end 2025-01-10 --limit 20
    python lgdb_minute_backfill.py --start 2025-01-02 --end 2025-01-10 --dry-run
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import threading

import httpx
import polars as pl

from app.services.lgdb_endpoint import LGDB_URL

TABLE = "kline_minute"
SOURCE_TAG = "lgdb"
WORKERS = 16

SCHEMA = {
    "symbol": pl.Utf8,
    "datetime": pl.Datetime("us"),
    "open": pl.Float64,
    "close": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "volume": pl.Float64,   # 手
    "amount": pl.Float64,   # 元
    "source": pl.Utf8,
}

_TLS = threading.local()


def _client() -> httpx.Client:
    """线程本地 client（httpx.Client 连接池非线程安全，共用会 Bad file descriptor）。"""
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(30.0, read=600.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )
        _TLS.client = c
    return c


def resolve_data_dir() -> Path:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from app.config import settings  # type: ignore

        return Path(settings.data_dir)
    except Exception:  # noqa: BLE001
        here = Path(__file__).resolve()
        for up in here.parents:
            cand = up / "data"
            if (cand / TABLE).is_dir() or (cand / "kline_daily").is_dir():
                return cand
        raise SystemExit("找不到 TSP data 目录")


def bare_to_symbol(code: str) -> str:
    c = str(code).strip()
    if "." in c:
        return c
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"{c}.BJ"
    if c.startswith(("6", "5", "9")):
        return f"{c}.SH"
    return f"{c}.SZ"


def fetch_minutes(symbol_bare: str, prefix: str) -> list[dict]:
    """取一只股票在 prefix 下的全部分钟记录（prefix 形如 '2025' 或 '20250102'）。"""
    key = f"分钟k:{symbol_bare}:{prefix}*"
    try:
        r = _client().get(LGDB_URL, params={"cmd": "vals", "t": key, "json": "1"})
        r.raise_for_status()
        data = r.json()
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(data, list):
        data = [data]

    sym = bare_to_symbol(symbol_bare)
    out = []
    for v in data:
        if not isinstance(v, dict):
            continue
        d = str(v.get("date") or "")
        if len(d) != 14:
            continue
        out.append(
            {
                "symbol": sym,
                "date_key": d[:8],
                "datetime": f"{d[0:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}:{d[12:14]}",
                "open": float(v.get("open") or 0),
                "close": float(v.get("close") or 0),
                "high": float(v.get("high") or 0),
                "low": float(v.get("low") or 0),
                "volume": round(float(v.get("volume") or 0) / 100.0, 2),  # 股->手
                "amount": float(v.get("amount") or 0),
                "source": SOURCE_TAG,
            }
        )
    return out


def list_symbols(limit: int | None = None) -> list[str]:
    """取股票列表：优先用 TSP 现有 kline_daily 的 symbol（去重后的裸码）。"""
    here = Path(__file__).resolve()
    data_dir = None
    for up in here.parents:
        if (up / "data" / "kline_daily").is_dir():
            data_dir = up / "data"
            break
    if data_dir is None:
        raise SystemExit("找不到 kline_daily 目录")

    syms: set[str] = set()
    for part in (data_dir / "kline_daily").glob("date=*/part.parquet"):
        try:
            syms.update(pl.read_parquet(part, columns=["symbol"])["symbol"].to_list())
        except Exception:  # noqa: BLE001
            continue
    bare = sorted({s.split(".")[0] for s in syms})
    return bare[:limit] if limit else bare


def write_by_day(rows: list[dict], data_dir: Path, keep_last: bool = True) -> dict[str, int]:
    """按日期分组写 date=YYYY-MM-DD/part.parquet。返回 {day: rows}。"""
    if not rows:
        return {}
    df = pl.DataFrame(rows)
    df = df.with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )
    written: dict[str, int] = {}
    for (day,), g in df.group_by(["date_key"], maintain_order=True):
        partition = data_dir / TABLE / f"date={day[0:4]}-{day[4:6]}-{day[6:8]}"
        target = partition / "part.parquet"
        cur = g.select([c for c in SCHEMA if c in g.columns]).cast(
            {k: v for k, v in SCHEMA.items() if k in g.columns}
        )
        if target.exists():
            try:
                old = pl.read_parquet(target)
                if keep_last:
                    cur = pl.concat([old, cur], how="vertical_relaxed")
                else:
                    cur = pl.concat([cur, old], how="vertical_relaxed")
            except Exception:  # noqa: BLE001
                pass
        from app.services.kline_sync import _write_minute_partition

        # 统一走分钟分区写入口：单写者守卫 + 进程内/flock 互斥 + 原子替换。
        written[day] = _write_minute_partition(
            cur, data_dir / TABLE, writer="minute_pipeline"
        )
    return written


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--end", help="结束日期 YYYY-MM-DD")
    ap.add_argument("--dates", help="逗号分隔的具体日期")
    ap.add_argument("--limit", type=int, default=None, help="只处理前 N 只(冒烟)")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--day-workers", type=int, default=4, help="日期级并发")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--per-day",
        action="store_true",
        help="按天逐日请求(慢但省内存)；默认按年整段拉取",
    )
    args = ap.parse_args()

    data_dir = resolve_data_dir()
    print(f"data_dir = {data_dir}")

    days: list[str] = []
    if args.dates:
        days = [d.strip().replace("-", "") for d in args.dates.split(",") if d.strip()]
    elif args.start:
        d0 = date.fromisoformat(args.start)
        d1 = date.fromisoformat(args.end) if args.end else d0
        from app.services.lgdb_ext_backfill_mp import trading_days as _trading_days

        days.extend(d.replace("-", "") for d in _trading_days(d0, d1))
    else:
        raise SystemExit("请给出 --start/--end 或 --dates")

    syms = list_symbols(args.limit)
    print(f"股票 {len(syms)} 只, 目标日期 {len(days)} 天 ({days[0]}..{days[-1]})")
    if not args.per_day:
        years = sorted({d[:4] for d in days})
        print(f"按年整段拉取: {years}")
        prefixes = years
    else:
        prefixes = days

    t0 = time.time()
    written_total = 0
    fails = 0

    # 按天处理：单股单天只需 30KB/0.01s，按年整段拉会被整年数据淹没。
    # 日期级并发 + 线程本地 client，实测 >300 req/s。
    def _one_day(day: str) -> tuple[str, int, int]:
        rows: list[dict] = []
        f = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(fetch_minutes, s, day) for s in syms]
            for fut in as_completed(futs):
                try:
                    rows.extend(fut.result())
                except Exception:  # noqa: BLE001
                    f += 1
        if not rows:
            return day, 0, f
        if args.dry_run:
            return day, len(rows), f
        w = write_by_day(rows, data_dir)
        return day, sum(w.values()), f

    day_workers = max(1, args.day_workers)
    print(f"并发: {day_workers} 天 x {args.workers} 只", flush=True)
    n = 0
    with ThreadPoolExecutor(max_workers=day_workers) as dpool:
        futs = {dpool.submit(_one_day, d): d for d in days}
        for fut in as_completed(futs):
            n += 1
            d = futs[fut]
            try:
                day, cnt, f = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"{d}: FAILED {e!r}", flush=True)
                continue
            written_total += cnt
            fails += f
            el = time.time() - t0
            eta = (len(days) - n) / max(n / el, 1e-9) / 60
            print(
                f"[{n}/{len(days)}] {d}: rows={cnt} fails={f} "
                f"| {el/60:.1f}min ETA {eta:.0f}min",
                flush=True,
            )

    print(f"完成: {written_total} 行, fails={fails}, 用时 {(time.time()-t0)/60:.1f} 分钟")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
