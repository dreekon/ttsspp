#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 LGDB「复权」表补 TSP adj_factor 的历史除权事件（2014 年以前）。

背景
----
TSP 的 adj_factor/all.parquet 只有 41132 条、覆盖 2014-01-14 起；
LGDB「复权」表有 59272 条、覆盖 1991 年起，其中 2014 年前 16644 条。
缺这段历史会让 2000-2013 的 enriched 无法做前复权（因子缺 → 等于不复权），
跨年价格不可比。

字段映射（实测核对 000001 2014-06-12 / 2015-04-13）
----------------------------------------------------
    LGDB div    -> TSP dividend      每股现金分红
    LGDB give   -> 并入 TSP bonus    每股送股
    LGDB trans  -> 并入 TSP bonus    每股转增（A股送转同效，TSP 只留一个比例）
    LGDB mult   -> TSP ex_factor     本次除权因子
    LGDB cum    -> 无对应，丢弃      累计因子（TSP 侧用 ex_factor 链自算）

注意：LGDB 的 mult 是 3 位小数（1.217），TSP 现有值是 9 位精度（1.216942...）。
本脚本**只补 2014 年以前**的行，不动 TSP 已有行，避免精度倒退回填。

用法
----
    python lgdb_adj_factor_backfill.py --before 2014-01-14            # 补 2014 前
    python lgdb_adj_factor_backfill.py --before 2014-01-14 --dry-run
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
import polars as pl

from app.services.lgdb_endpoint import LGDB_URL

TARGET = "adj_factor/all.parquet"

SCHEMA = {
    "symbol": pl.Utf8,
    "trade_date": pl.Date,
    "ex_factor": pl.Float64,
    "dividend": pl.Float64,
    "bonus": pl.Float64,
    "allot": pl.Float64,
    "allot_price": pl.Float64,
    "prev_close": pl.Float64,
}

import threading

_TLS = threading.local()


def _client() -> httpx.Client:
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(20.0, read=120.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )
        _TLS.client = c
    return c


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / "adj_factor").is_dir():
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


def fetch_all_events() -> list[dict]:
    """一次取回复权表全部 key，再逐条取 value（59272 条）。"""
    r = _client().get(
        LGDB_URL, params={"cmd": "keys", "t": "复权", "json": "1"}, timeout=600.0
    )
    r.raise_for_status()
    keys = [k for k in r.json() if isinstance(k, str) and k.count(":") >= 2]
    print(f"复权表 keys: {len(keys)}")
    return keys


def fetch_one(key: str) -> dict | None:
    try:
        r = _client().get(LGDB_URL, params={"cmd": "vals", "t": key, "json": "1"})
        r.raise_for_status()
        d = r.json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(d, list):
        if not d:
            return None
        d = d[0]
    if not isinstance(d, dict):
        return None
    parts = key.split(":")
    code, ymd = parts[1], parts[2]
    if len(ymd) != 8:
        return None
    try:
        div = float(d.get("div") or 0)
        give = float(d.get("give") or 0)
        trans = float(d.get("trans") or 0)
        mult = float(d.get("mult") or 0)
    except (TypeError, ValueError):
        return None
    if not mult or mult <= 0:
        return None
    return {
        "symbol": bare_to_symbol(code),
        "trade_date": f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}",
        "ex_factor": mult,
        # A 股送股(give)与转增(trans)对股本同效，TSP 只有一个 bonus 字段
        "bonus": give + trans,
        "dividend": div,
        "allot": 0.0,
        "allot_price": 0.0,
        "prev_close": None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", default="2014-01-14", help="只补该日期之前的事件")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--workers", type=int, default=16)
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    target = data_dir / TARGET
    cur = pl.read_parquet(target)
    print(f"现有 adj_factor: {cur.height} 行, "
          f"{cur['trade_date'].min()} ~ {cur['trade_date'].max()}")

    cutoff = pl.lit(a.before).str.to_date("%Y-%m-%d")
    keys = fetch_all_events()
    picked = [k for k in keys if k.split(":")[2] < a.before.replace("-", "")]
    print(f"需补（{a.before} 前）: {len(picked)} 条")

    rows: list[dict] = []
    fails = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        futs = [pool.submit(fetch_one, k) for k in picked]
        for i, f in enumerate(as_completed(futs), 1):
            try:
                r = f.result()
                if r:
                    rows.append(r)
            except Exception:  # noqa: BLE001
                fails += 1
            if i % 3000 == 0:
                print(f"  {i}/{len(picked)} ({time.time()-t0:.0f}s)", flush=True)

    print(f"取回 {len(rows)} 条, 失败 {fails}")
    if not rows:
        print("无可补数据")
        return 1

    new = pl.DataFrame(rows).with_columns(
        pl.col("trade_date").str.to_date("%Y-%m-%d")
    )
    # 与现有行去重：以 (symbol, trade_date) 为准，现有优先（精度更高）
    merged = pl.concat([cur, new.select(list(SCHEMA.keys()))], how="vertical_relaxed")
    merged = merged.unique(subset=["symbol", "trade_date"], keep="first").sort(
        ["symbol", "trade_date"]
    )
    added = merged.height - cur.height
    print(f"合并后: {merged.height} 行 (新增 {added})")

    if a.dry_run:
        print("[dry-run] 样例:")
        print(
            merged.filter(pl.col("trade_date") < cutoff)
            .filter(pl.col("symbol") == "000001.SZ")
            .head(5)
        )
        return 0

    backup = target.with_suffix(".parquet.bak")
    if not backup.exists():
        cur.write_parquet(backup)
        print(f"备份 -> {backup}")
    from app.tickflow.repository import assert_canonical_write_path

    assert_canonical_write_path(target, "adj_factor_sync")
    merged.write_parquet(target)
    print(f"已写入 {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
