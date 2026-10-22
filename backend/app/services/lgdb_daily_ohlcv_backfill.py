#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 日K 基础行情(OHLCV)历史回补 -> TSP kline_daily 缺失分区。

背景
----
kline_daily 现有 3107 个分区，最早 2014-01-07。LGDB 日k 覆盖 2000-01-04 起
共 6492 个交易日。本项目已用 lgdb_daily_ext_backfill.py 把扩展字段写进了
kline_daily_ext（含 2000-2013 共 1238 个分区），但那段没有对应的 kline_daily
行可 join，等于"只有扩展字段、没有行情本体"。

本脚本补的就是这半边：把 LGDB 的 OHLCV 按 TSP 口径写入 kline_daily。

写入口径 (与原表逐字对齐, 2026-10-22 实测)
-----------------------------------------
原表 3086 个历史分区是 **8 列**：
    symbol, date, open, high, low, close, volume, amount
仅 21 个近期分区多出 quote_ts。因此本脚本一律按 8 列写，不加 quote_ts，
保证与历史分区同构。

单位：
    volume: LGDB=股 -> TSP=手，÷100 并 round（与 lgdb_daily_ext 一致）
    amount: 两边同为元，直接使用

安全约束
--------
- **只写缺失分区**。目标日期若已存在 kline_daily/date=XXX/part.parquet，
  默认跳过（--overwrite 才覆盖），绝不碰 TSP 既有数据。
- 幂等：同一分区重跑结果一致（unique on (symbol, date)）。
- 默认只处理 2014-01-06 及更早，避免误伤现有区间。

用法
----
    python lgdb_daily_ohlcv_backfill.py                       # 默认补 2000-01-04..2014-01-06
    python lgdb_daily_ohlcv_backfill.py --start 2000-01-04 --end 2005-12-30
    python lgdb_daily_ohlcv_backfill.py --dates 2001-01-02 --dry-run
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import httpx
import polars as pl

LGDB_URL = "http://10.10.10.15:7899"
TABLE = "kline_daily"
WORKERS = 12

# 与 kline_daily 历史分区完全一致的 8 列及类型
SCHEMA = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,   # 手
    "amount": pl.Float64,   # 元
}

_TLS = threading.local()


def _client() -> httpx.Client:
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(15.0, read=120.0),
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
            if (up / "data" / TABLE).is_dir():
                return up / "data"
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


def fetch_symbol_day(symbol_bare: str, ymd: str) -> dict | None:
    """取单只股票单日 OHLCV；无数据返回 None。"""
    try:
        r = _client().get(
            LGDB_URL, params={"cmd": "vals", "t": f"日k:{symbol_bare}:{ymd}", "json": "1"}
        )
        r.raise_for_status()
        data = r.json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(data, list):
        if not data:
            return None
        v = data[0]
    else:
        v = data
    if not isinstance(v, dict):
        return None
    d = str(v.get("date") or "")
    if len(d) != 8:
        return None
    return {
        "symbol": bare_to_symbol(symbol_bare),
        "date": f"{d[0:4]}-{d[4:6]}-{d[6:8]}",
        "open": float(v.get("open") or 0),
        "high": float(v.get("high") or 0),
        "low": float(v.get("low") or 0),
        "close": float(v.get("close") or 0),
        "volume": round(float(v.get("volume") or 0) / 100.0),  # 股 -> 手
        "amount": float(v.get("amount") or 0),
    }


_DAILY_INDEX: dict[str, list[str]] | None = None


def _index_cache_path() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data").is_dir():
            return up / "data" / ".cache" / "lgdb_daily_index.json"
    return Path("/tmp/lgdb_daily_index.json")


def _load_daily_index() -> dict[str, list[str]]:
    """date(YYYYMMDD) -> [code]，复用 ext 回补生成的索引缓存。"""
    global _DAILY_INDEX
    if _DAILY_INDEX is not None:
        return _DAILY_INDEX
    cache = _index_cache_path()
    if cache.is_file():
        try:
            import json as _json

            with cache.open(encoding="utf-8") as f:
                _DAILY_INDEX = _json.load(f)
            print(f"  复用日期索引缓存 ({len(_DAILY_INDEX)} 天)")
            return _DAILY_INDEX
        except Exception:  # noqa: BLE001
            pass
    print("  拉取 LGDB 日k 全表 keys 构建索引（约 14s）...")
    r = _client().get(
        LGDB_URL, params={"cmd": "keys", "t": "日k", "json": "1"}, timeout=600.0
    )
    r.raise_for_status()
    idx: dict[str, list[str]] = {}
    for k in r.json():
        if not isinstance(k, str):
            continue
        p = k.split(":")
        if len(p) >= 3:
            idx.setdefault(p[2], []).append(p[1])
    _DAILY_INDEX = idx
    try:
        import json as _json

        cache.parent.mkdir(parents=True, exist_ok=True)
        with cache.open("w", encoding="utf-8") as f:
            _json.dump(idx, f)
    except Exception:  # noqa: BLE001
        pass
    return idx


def write_partition(rows: list[dict], out_dir: Path, d: str) -> int:
    df = pl.DataFrame(rows).with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
    df = df.select(list(SCHEMA.keys())).cast(SCHEMA)
    df = df.unique(subset=["symbol", "date"], keep="last").sort("symbol")
    part = out_dir / f"date={d}"
    part.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part / "part.parquet")
    return df.height


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2000-01-04")
    ap.add_argument("--end", default="2014-01-06")
    ap.add_argument("--dates", help="逗号分隔具体日期")
    ap.add_argument("--limit", type=int, default=None, help="每天只取前 N 只(冒烟)")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--day-workers", type=int, default=6)
    ap.add_argument("--overwrite", action="store_true", help="覆盖已存在分区(危险)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    data_dir = resolve_data_dir()
    out_dir = data_dir / TABLE
    print(f"data_dir = {data_dir}")
    print(f"target   = {out_dir} (8 列历史口径, 不含 quote_ts)")
    if not args.overwrite:
        print("模式     = 只补缺失分区，已存在的日期一律跳过")

    if args.dates:
        dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    else:
        d0 = date.fromisoformat(args.start)
        d1 = date.fromisoformat(args.end)
        dates, cur = [], d0
        while cur <= d1:
            if cur.weekday() < 5:
                dates.append(cur.strftime("%Y-%m-%d"))
            cur += timedelta(days=1)
    print(f"候选日期 {len(dates)} 天 ({dates[0]}..{dates[-1]})")

    idx = _load_daily_index()

    def _process_day(d: str) -> tuple[str, int, int, str]:
        ymd = d.replace("-", "")
        target = out_dir / f"date={d}" / "part.parquet"
        if target.exists() and not args.overwrite:
            return d, 0, 0, "skip-exists"

        codes = idx.get(ymd, [])
        if args.limit:
            codes = codes[: args.limit]
        if not codes:
            return d, 0, 0, "no-lgdb"

        rows: list[dict] = []
        fails = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(fetch_symbol_day, c, ymd) for c in codes]
            for fut in as_completed(futs):
                try:
                    r = fut.result()
                    if r:
                        rows.append(r)
                except Exception:  # noqa: BLE001
                    fails += 1
        if not rows:
            return d, 0, fails, "empty"
        if args.dry_run:
            return d, len(rows), fails, "dry-run"
        n = write_partition(rows, out_dir, d)
        return d, n, fails, "written"

    grand = 0
    skipped = 0
    t0 = time.time()
    n_done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.day_workers)) as dpool:
        futs = {dpool.submit(_process_day, d): d for d in dates}
        for fut in as_completed(futs):
            d = futs[fut]
            try:
                d_, n, fails, status = fut.result()
            except Exception as e:  # noqa: BLE001
                print(f"{d}: FAILED {e!r}", flush=True)
                continue
            n_done += 1
            if status == "skip-exists":
                skipped += 1
                continue
            grand += n
            if status in ("written", "dry-run"):
                el = time.time() - t0
                eta = (len(dates) - n_done) / max(n_done / el, 1e-9) / 60
                print(
                    f"[{n_done}/{len(dates)}] {d}: rows={n} fails={fails} "
                    f"{status} | {el/60:.1f}min ETA {eta:.0f}min",
                    flush=True,
                )

    print(
        f"完成: 写入 {grand} 行, 跳过已存在 {skipped} 天, "
        f"用时 {(time.time()-t0)/60:.1f} 分钟"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
