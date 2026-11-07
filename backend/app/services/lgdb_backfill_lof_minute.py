#!/usr/bin/env python3
"""LOF/REIT 分钟K 回补 — LGDB .15 `分钟k` → `kline_etf_minute` 分区。

## 为什么需要单独一个脚本

`kline_etf_minute` 最早分区是 **2026-10-14**（ETF/LOF 盘中落盘接入那天），
而 LGDB 里 LOF 的分钟K 从 **2026-06-24** 就有（ETF 更早，2025-01-02）。
2026-10-23 LOF 并入 `instruments_etf` 后它们走 ETF 链路，历史分钟K 因此出现
`2026-06-24 ~ 2026-10-13` 的缺口 —— 本脚本补这一段。

现有 `backfill_minute_from_lgdb.py` 只写 `kline_minute`（股票表），且 symbol
池来自 `kline_daily`；LOF 不在其中，写进去也会被 `resolve_asset_type` 判成
stock 后读不到。故本脚本单独写 ETF 表。

## 单位口径（最易错）

| 字段 | LGDB | TSP 契约 | 处理 |
| --- | --- | --- | --- |
| `volume` | **股** | **手** | `÷100` |
| `amount` | 元 | 元 | 原样 |
| `date` | `YYYYMMDDHHMMSS` int | datetime | 解析 |

注意：`services/lgdb_*_backfill.py` 系列用 `round(股/100)`，而
`plugins/fuyao`、`plugins/tdxquant` 用 `math.floor(股/100)`。本脚本跟
`backfill_minute_from_lgdb.py` 保持一致用 `/100.0`（不取整，保留浮点，
分钟K 的成交量本身就可能非整百股）。

## 幂等

复用 `kline_sync._write_minute_partition`（读旧→concat→unique(symbol,datetime)
→原子写），已有 `source=gtimg` 的官方行不会被覆盖（keep=last 且本脚本先写）。

## 用法

    # 只补 LOF（默认）
    backend/.venv/bin/python backend/app/services/lgdb_backfill_lof_minute.py

    # 指定区间
    ... --start 2026-06-24 --end 2026-10-13

    # 连 ETF 一起补（ETF 在 LGDB 从 2025-01-02 起）
    ... --what all --start 2025-01-02 --end 2026-10-13

    # 只跑不写
    ... --dry-run
"""
from __future__ import annotations

import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import httpx

from app.services.lgdb_endpoint import LGDB_URL

SOURCE_TAG = "lgdb"

# 上游 ETF 列表不覆盖的基金码段（LOF / REIT / 科创板基金）
FUND_PREFIXES = (
    "160", "161", "162", "163", "164", "165", "166", "167", "168", "169",
    "180", "501", "502", "506", "508",
)

WORKERS = 12
_SESSION = httpx.Client(timeout=httpx.Timeout(10.0, read=60.0))


def _data_dir() -> Path:
    try:
        from app.config import settings  # type: ignore

        return Path(settings.data_dir)
    except Exception:  # noqa: BLE001
        here = Path(__file__).resolve()
        for up in here.parents:
            cand = up / "data"
            if (cand / "instruments_etf").is_dir():
                return cand
        raise SystemExit("找不到 TSP data 目录")


def _bare_to_symbol(code: str) -> str:
    """裸码 → TSP symbol。LOF 段: 16x/18x → SZ, 50x → SH。"""
    c = str(code).strip()
    if "." in c:
        return c
    if c.startswith(("160", "161", "162", "163", "164", "165", "166", "167", "168", "169", "180")):
        return f"{c}.SZ"
    if c.startswith(("501", "502", "506", "508")):
        return f"{c}.SH"
    # 兜底：沿用股票规则（本脚本正常不会走到）
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"{c}.BJ"
    if c.startswith(("6", "5", "9")):
        return f"{c}.SH"
    return f"{c}.SZ"


def list_lof_symbols() -> list[str]:
    """从 instruments_etf 取基金码段标的（裸码）。"""
    import polars as pl

    p = _data_dir() / "instruments_etf" / "instruments_etf.parquet"
    if not p.exists():
        raise SystemExit(f"找不到 {p}")
    df = pl.read_parquet(p, columns=["symbol"])
    return sorted(
        s.split(".")[0]
        for s in df["symbol"].to_list()
        if str(s)[:3] in FUND_PREFIXES
    )


def list_etf_symbols() -> list[str]:
    """从 instruments_etf 取纯 ETF（非基金码段）标的（裸码）。"""
    import polars as pl

    p = _data_dir() / "instruments_etf" / "instruments_etf.parquet"
    if not p.exists():
        raise SystemExit(f"找不到 {p}")
    df = pl.read_parquet(p, columns=["symbol"])
    return sorted(
        s.split(".")[0]
        for s in df["symbol"].to_list()
        if str(s)[:3] not in FUND_PREFIXES
    )


def fetch_one_day(symbol_bare: str, yyyymmdd: str) -> list[dict]:
    """取一只标的某日的全部分钟记录 → TSP 契约行（volume 股→手）。"""
    try:
        r = _SESSION.get(
            LGDB_URL,
            params={"cmd": "vals", "t": f"分钟k:{symbol_bare}:{yyyymmdd}*", "json": "1"},
        )
        r.raise_for_status()
        rows = r.json()
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(rows, list):
        rows = [rows] if rows else []

    symbol = _bare_to_symbol(symbol_bare)
    out: list[dict] = []
    for v in rows:
        if not isinstance(v, dict):
            continue
        d = str(v.get("date") or "")
        if len(d) < 14:
            continue
        dt = f"{d[0:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}:00"
        out.append({
            "symbol": symbol,
            "datetime": dt,
            "open": float(v.get("open") or 0),
            "high": float(v.get("high") or 0),
            "low": float(v.get("low") or 0),
            "close": float(v.get("close") or 0),
            "volume": float(v.get("volume") or 0) / 100.0,   # 股 → 手
            "amount": float(v.get("amount") or 0),
            "source": SOURCE_TAG,
        })
    return out


def _trading_days(start: date, end: date) -> list[str]:
    out: list[str] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="LOF/ETF 分钟K 从 LGDB 回补到 kline_etf_minute")
    ap.add_argument("--start", default="2026-06-24", help="起始日期 YYYY-MM-DD")
    ap.add_argument("--end", default="2026-10-13", help="结束日期 YYYY-MM-DD")
    ap.add_argument("--what", choices=("lof", "etf", "all"), default="lof")
    ap.add_argument("--symbols", help="显式指定裸码，逗号分隔（覆盖 --what）")
    ap.add_argument("--workers", type=int, default=WORKERS)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.symbols:
        symbols = [s.strip().split(".")[0] for s in args.symbols.split(",") if s.strip()]
    elif args.what == "lof":
        symbols = list_lof_symbols()
    elif args.what == "etf":
        symbols = list_etf_symbols()
    else:
        symbols = list_lof_symbols() + list_etf_symbols()

    d0 = date.fromisoformat(args.start)
    d1 = date.fromisoformat(args.end)
    days = _trading_days(d0, d1)
    print(f"标的 {len(symbols)} 只, 日期 {len(days)} 天 ({args.start} ~ {args.end})", flush=True)
    if not symbols or not days:
        print("无标的或无日期，退出")
        return 0

    data_dir = _data_dir()
    out_dir = data_dir / "kline_etf_minute"
    print(f"写入目录: {out_dir}", flush=True)

    from app.services.kline_sync import _write_minute_partition
    import polars as pl

    t_all = time.time()
    total_written = total_rows = 0
    for i, ymd in enumerate(days, 1):
        t0 = time.time()
        rows: list[dict] = []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(fetch_one_day, s, ymd): s for s in symbols}
            for fut in as_completed(futs):
                try:
                    rows.extend(fut.result())
                except Exception as e:  # noqa: BLE001
                    print(f"  {futs[fut]} {ymd}: {e}", file=sys.stderr)
        if not rows:
            print(f"[{i}/{len(days)}] {ymd}: 无数据", flush=True)
            continue
        df = pl.DataFrame(rows).with_columns(
            pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
        )
        n_sym = df["symbol"].n_unique()
        if args.dry_run:
            print(f"[{i}/{len(days)}] {ymd}: DRY-RUN rows={df.height} symbols={n_sym} "
                  f"({time.time()-t0:.1f}s)", flush=True)
            total_rows += df.height
            continue
        written = _write_minute_partition(df, out_dir, writer="minute_pipeline")
        total_written += written
        total_rows += df.height
        print(f"[{i}/{len(days)}] {ymd}: rows={df.height} symbols={n_sym} "
              f"written={written} ({time.time()-t0:.1f}s)", flush=True)

    print(f"完成: 读 {total_rows} 行, 写 {total_written} 行, 总耗时 {time.time()-t_all:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
