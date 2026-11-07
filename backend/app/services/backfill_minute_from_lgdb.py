#!/usr/bin/env python3
"""历史分钟K回补 — LGDB .15 → TSP kline_minute 分区 (股→手 ÷100)。

用法 (在 NAS 上): python3 backfill_minute_from_lgdb.py [start_date end_date]
默认回补 2026-09-30 ~ 2026-10-13 (TSP parquet 缺口期)。
读: LGDB .15 分钟k (股口径, HHMMSS key)  写: kline_minute/date= 分区 (手口径, source=lgdb)
幂等: 复用 _write_minute_partition unique(symbol,datetime) — 已有官方 gtimg 数据不被覆盖
(keep=last: 后写的胜, 若担心覆盖可先跑回补再让盘中 gtimg tick 自然接管)。
"""
from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from app.services.lgdb_endpoint import LGDB_URL

try:
    from app.config import settings as _settings

    DATA_DIR = Path(_settings.data_dir)
except Exception:  # noqa: BLE001
    DATA_DIR = Path(__file__).resolve().parents[3] / "data"
SOURCE_TAG = "lgdb"
WORKERS = 12

_SESSION = httpx.Client(timeout=httpx.Timeout(10.0, read=60.0))


def lgdb_vals(table: str) -> list:
    r = _SESSION.get(LGDB_URL, params={"cmd": "vals", "t": table, "json": "1"})
    r.raise_for_status()
    return r.json()


def fetch_one_day(symbol_bare: str, yyyymmdd: str) -> list[dict]:
    rows = lgdb_vals(f"分钟k:{symbol_bare}:{yyyymmdd}*")
    out = []
    for v in rows:
        # v: {code, date(YYYYMMDDHHMMSS), open, close, high, low, volume(股), amount(元)}
        d = str(v.get("date"))
        dt = f"{d[0:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}:00"
        vol_hand = float(v.get("volume") or 0) / 100.0  # 股 → 手 (TSP 契约)
        out.append({
            "symbol": f"{symbol_bare}.{ {'5': 'SH', '6': 'SH', '0': 'SZ', '1': 'SZ', '2': 'SZ', '3': 'SZ' }.get(symbol_bare[0], 'BJ' if symbol_bare.startswith(('920','43','83','87','88')) else None) }",
            "datetime": dt,
            "open": float(v.get("open") or 0),
            "high": float(v.get("high") or 0),
            "low": float(v.get("low") or 0),
            "close": float(v.get("close") or 0),
            "volume": vol_hand,
            "amount": float(v.get("amount") or 0),
            "source": SOURCE_TAG,
        })
    return out


def main() -> None:
    start = sys.argv[1] if len(sys.argv) > 1 else "2026-09-30"
    end = sys.argv[2] if len(sys.argv) > 2 else "2026-10-13"
    symbols = [s.strip() for s in sys.argv[3].split(",")] if len(sys.argv) > 3 else None
    # 兼容带后缀输入 (600519.SH) → 裸码 (fetch_one_day 拼 LGDB key 用裸码)
    symbols = [s.split(".")[0] for s in symbols] if symbols else None

    if symbols is None:
        import json
        import os

        from pathlib import Path as _P

        # 禁止写死 NAS 卷路径：优先 ALLCODES_CACHE 环境变量，其次仓库 data/ 下，最后明确报错
        _cands = []
        if os.environ.get("ALLCODES_CACHE"):
            _cands.append(_P(os.environ["ALLCODES_CACHE"]))
        _cands.append(_P(__file__).resolve().parents[3] / "data" / "allcodes_cache.json")
        cache = None
        for _c in _cands:
            if _c.is_file():
                cache = json.loads(_c.read_text(encoding="utf-8"))
                break
        if cache is None:
            raise SystemExit(
                "未找到 allcodes_cache.json —— 请显式传入 symbols，"
                "或把全量代码缓存放到 data/allcodes_cache.json / 设置 ALLCODES_CACHE"
            )
        bare = [c for c in cache["codes"] if len(c) == 6 and c.isdigit()]
        symbols = bare
    print(f"回补 {start} ~ {end}, {len(symbols)} 只")

    from app.services.kline_sync import _write_minute_partition

    d0 = date.fromisoformat(start)
    d1 = date.fromisoformat(end)
    days = []
    cur = d0
    while cur <= d1:
        if cur.weekday() < 5:
            days.append(cur.strftime("%Y%m%d"))
        cur += timedelta(days=1)
    print("交易日:", days)

    for ymd in days:
        t0 = time.time()
        all_rows: list[dict] = []
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(fetch_one_day, s, ymd): s for s in symbols}
            for fut in as_completed(futs):
                try:
                    all_rows.extend(fut.result())
                except Exception as e:  # noqa: BLE001
                    print(f"  {futs[fut]} {ymd}: {e}")
        if not all_rows:
            print(f"{ymd}: 无数据")
            continue
        df = pl_rows(all_rows)
        written = _write_minute_partition(
            df, DATA_DIR / "kline_minute", writer="minute_pipeline"
        )
        print(f"{ymd}: rows={df.height} symbols={df['symbol'].n_unique()} written={written} ({time.time()-t0:.1f}s)")


def pl_rows(rows: list[dict]):
    import polars as pl
    return pl.DataFrame(rows).with_columns(
        pl.col("datetime").str.to_datetime("%Y-%m-%d %H:%M:%S", time_unit="us")
    )


if __name__ == "__main__":
    main()
