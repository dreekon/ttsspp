#!/usr/bin/env python3
"""按 LGDB 权威源补回 ETF 日K 某日缺失的品种（不造数、不删行、不丢列）。

## 解决什么

2026-11-04 的 `kline_etf_daily` 只有 2109 行，比前一交易日少 87 只 ——
57 只 508xxx + 23 只 180xxx REIT/LOF。它们**在 ETF 维表和日K里都有**，
但不在 `kline_etf_daily_ext` 里（回补脚本的白名单取 ext∩维表），于是既没有
新行写入，又被当"污染"从既有分区里清掉。

补数顺序按「权威优先、合成兜底」：

1. LGDB 日k（权威）→ 打 `source=lgdb`
2. 当日 `kline_etf_minute`（同源 gtimg 的分钟，按 O/H/L/C=首/最高/最低/末 聚合）
   → 打 `source=gtimg_agg`。这是同一天同一源的重新聚合，不是造假。
3. 两处都没有 → **保持缺失并如实报告**，绝不拿前一天的价格冒充当天。

## 用法

    backend/.venv/bin/python scripts/ops/repair_etf_daily_missing.py --date 2026-11-04 --dry-run
    backend/.venv/bin/python scripts/ops/repair_etf_daily_missing.py --date 2026-11-04
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import httpx
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.services.lgdb_backfill_lof_etf import (  # noqa: E402
    bare_code_to_symbol,
    write_into,
)
from app.services.lgdb_endpoint import LGDB_URL  # noqa: E402
from app.services.table_reader import partition_parquets

TABLE = "kline_etf_daily"


def _partition(data_dir: Path, table: str, day: str) -> list[Path]:
    return partition_parquets(data_dir / table / f"date={day}")


def _previous_day(data_dir: Path, table: str, day: str) -> tuple[str, list[str]] | None:
    parts = sorted(
        p for p in (data_dir / table).glob("date=*")
        if partition_parquets(p) and p.name[5:] < day
    )
    if not parts:
        return None
    prev = parts[-1]
    syms = pl.read_parquet(partition_parquets(prev), columns=["symbol"])["symbol"].to_list()
    return prev.name[5:], syms


def _fetch(client: httpx.Client, symbol: str, ymd: str) -> dict | None:
    code = symbol.split(".")[0]
    url = f"{LGDB_URL}/?cmd=get&t=日k:{code}:{ymd}&json=1"
    try:
        payload = client.get(url).json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    if not payload or payload.get("close") is None:
        return None
    volume = payload.get("volume")
    return {
        "symbol": symbol,
        "date": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}",
        "open": payload.get("open"),
        "high": payload.get("high"),
        "low": payload.get("low"),
        "close": payload.get("close"),
        # LGDB volume 是股, TSP 日K 是手
        "volume": None if volume is None else round(volume / 100),
        "amount": payload.get("amount"),
    }


def _aggregate_minute(data_dir: Path, day: str, symbols: list[str]) -> list[dict]:
    """用当日 ETF 分钟K 重新聚合日K（与盘中聚合落盘同口径）。"""
    parts = sorted((data_dir / "kline_etf_minute" / f"date={day}").glob("*.parquet"))
    if not parts or not symbols:
        return []
    frame = pl.concat(
        [pl.read_parquet(p, columns=["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]) for p in parts]
    ).filter(pl.col("symbol").is_in(symbols))
    if frame.is_empty():
        return []
    agg = (
        frame.sort(["symbol", "datetime"])
        .group_by("symbol")
        .agg(
            pl.col("open").first().alias("open"),
            pl.col("high").max().alias("high"),
            pl.col("low").min().alias("low"),
            pl.col("close").last().alias("close"),
            pl.col("volume").sum().alias("volume"),
            pl.col("amount").sum().alias("amount"),
        )
        .with_columns(pl.lit(day).alias("date"))
    )
    return agg.to_dicts()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="YYYY-MM-DD")
    ap.add_argument("--data-dir", type=Path, default=Path("data"))
    ap.add_argument("--table", default=TABLE)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--fix-amount", action="store_true",
                    help="把 amount<=0 或 ==10000 的行按当日分钟K 重算（只覆盖 amount 一列）")
    args = ap.parse_args()

    data_dir = args.data_dir
    target = _partition(data_dir, args.table, args.date)
    if not target:
        print(f"分区不存在: {data_dir / args.table / f'date={args.date}'}")
        return 1
    have = set(pl.read_parquet(target, columns=["symbol"])["symbol"].to_list())
    prev = _previous_day(data_dir, args.table, args.date)
    if prev is None:
        print("找不到更早的分区, 无法确定应有品种")
        return 1
    prev_day, prev_syms = prev

    if args.fix_amount:
        now = pl.read_parquet(target, missing_columns="insert")
        bad = now.filter(
            (pl.col("volume") > 0)
            & ((pl.col("amount") <= 0) | (pl.col("amount") == 10000))
        )
        print(f"坏 amount 行: {bad.height}")
        if bad.height:
            fixed = _aggregate_minute(data_dir, args.date, sorted(set(bad["symbol"])))
            if fixed:
                write_into(
                    data_dir, args.table, {args.date: fixed},
                    dry_run=args.dry_run, allowed=sorted(r["symbol"] for r in fixed),
                    auth_columns=("amount",), report={},
                )
                print(f"{'[dry-run] ' if args.dry_run else ''}按分钟口径修正 amount: {len(fixed)} 只")
        if args.dry_run:
            return 0

    missing = sorted(set(prev_syms) - have)
    print(f"{args.table} {args.date}: {len(have)} 行, 前一交易日 {prev_day} {len(prev_syms)} 只, 缺 {len(missing)} 只")
    if not missing:
        return 0

    ymd = args.date.replace("-", "")
    rows_lgdb = []
    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for i, sym in enumerate(missing, 1):
            row = _fetch(client, sym, ymd)
            if row:
                rows_lgdb.append(row)
            if i % 20 == 0:
                print(f"  取数 {i}/{len(missing)} 取回 {len(rows_lgdb)}", flush=True)
    got = {r["symbol"] for r in rows_lgdb}
    rest = sorted(set(missing) - got)
    rows_minute = _aggregate_minute(data_dir, args.date, rest)
    got |= {r["symbol"] for r in rows_minute}
    unresolvable = sorted(set(missing) - got)
    print(f"LGDB 权威可取回 {len(rows_lgdb)} 只；当日分钟K 可重聚合 {len(rows_minute)} 只；"
          f"仍缺 {len(unresolvable)} 只（源侧无数据, 不造假）")
    if unresolvable:
        print(f"  仍缺样例: {unresolvable[:10]}")
    if not rows_lgdb and not rows_minute:
        return 0

    report: dict = {}
    # D07 红线：gtimg 分钟聚合不得写 canonical ETF 日K。
    # 权威 LGDB 行才进 canonical；分钟聚合只补 live 层，供盘中展示，次日由正式源覆盖。
    for rows, source, table in ((rows_lgdb, "lgdb", args.table),
                                (rows_minute, "gtimg_agg", f"{args.table}_live")):
        if not rows:
            continue
        write_into(
            data_dir, table, {args.date: rows},
            dry_run=args.dry_run, allowed=sorted(r["symbol"] for r in rows),
            fill_columns={"source": source}, report=report,
        )
    after = (
        len(pl.read_parquet(target, columns=["symbol"]))
        if not args.dry_run else len(have) + len(rows_lgdb) + len(rows_minute)
    )
    print(f"{'[dry-run] ' if args.dry_run else ''}canonical 写入后 {after} 行 "
          f"(+{len(rows_lgdb)} lgdb；{len(rows_minute)} 行分钟聚合只写 live), "
          f"purge={report.get('purged', 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
