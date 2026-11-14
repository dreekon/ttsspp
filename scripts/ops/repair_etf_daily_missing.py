#!/usr/bin/env python3
"""按 AxData 权威源补回 ETF 日K 某日缺失的品种（不造数、不删行、不丢列）。

## 解决什么

2026-11-04 的 `kline_etf_daily` 只有 2109 行，比前一交易日少 87 只 ——
57 只 508xxx + 23 只 180xxx REIT/LOF。它们**在 ETF 维表和日K里都有**，
但不在 `kline_etf_daily_ext` 里（回补脚本的白名单取 ext∩维表），于是既没有
新行写入，又被当"污染"从既有分区里清掉。

补数顺序按「权威优先、合成兜底」：

1. AxData `daily`（权威；2026-11-14 起取代 LGDB 直连）→ 打 `source=axdata`
2. 当日 `kline_etf_minute`（同源 gtimg 的分钟，按 O/H/L/C=首/最高/最低/末 聚合）
   → 打 `source=gtimg_agg`。这是同一天同一源的重新聚合，不是造假。
3. 两处都没有 → **保持缺失并如实报告**，绝不拿前一天的价格冒充当天。

单位：AxData `daily.vol` **已是手**，`mapping.daily_from_rows` 经 `norm_vol`
严格校验 `vol_unit="lot"` 后透传，**不得再 ÷100**（LGDB 时代那一步随源一起删除）。

## 用法

    backend/.venv/bin/python scripts/ops/repair_etf_daily_missing.py --date 2026-11-04 --dry-run
    backend/.venv/bin/python scripts/ops/repair_etf_daily_missing.py --date 2026-11-04
"""
from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.plugins.axdata.client import AxDataClient
from app.plugins.axdata.mapping import daily_from_rows, date_to_vendor
from app.services.axdata_backfill_lof_etf import write_into
from app.services.table_reader import partition_parquets

TABLE = "kline_etf_daily"
# 与 `plugins.axdata.provider._DAILY_FIELDS` 一致：`vol_unit` 必须取回，
# `norm_vol` 靠它确认「手」，缺了会按「未声明单位」返回 null。
QUERY_FIELDS = ["ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount", "vol_unit"]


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


def _fetch(client: AxDataClient, symbols: list[str], day: str) -> list[dict]:
    """取 `symbols` 在 `day` 的 AxData 日K，返回 `write_into` 需要的行。

    只认请求的标的：`daily_from_rows` 出来的 symbol 再与入参取交集，绝不把
    同一天的其它标的带进 canonical（2026-10-29 事故的教训）。
    """
    vendor_day = date_to_vendor(date.fromisoformat(day))
    rows: list[dict] = []
    for page in client.query_paged(
        "daily",
        fields=QUERY_FIELDS,
        filters={"ts_code": symbols},
        start_date=vendor_day,
        end_date=vendor_day,
    ):
        rows.extend(page)
    if not rows:
        return []
    frame = daily_from_rows(rows, asset_type="etf").filter(
        pl.col("symbol").is_in(symbols) & (pl.col("date").dt.strftime("%Y-%m-%d") == day)
    )
    if frame.is_empty():
        return []
    return frame.with_columns(pl.col("date").dt.strftime("%Y-%m-%d")).to_dicts()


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

    rows_axdata: list[dict] = []
    client = AxDataClient()
    try:
        rows_axdata = _fetch(client, missing, args.date)
    finally:
        client.close()
    got = {r["symbol"] for r in rows_axdata}
    rest = sorted(set(missing) - got)
    rows_minute = _aggregate_minute(data_dir, args.date, rest)
    got |= {r["symbol"] for r in rows_minute}
    unresolvable = sorted(set(missing) - got)
    print(f"AxData 权威可取回 {len(rows_axdata)} 只；当日分钟K 可重聚合 {len(rows_minute)} 只；"
          f"仍缺 {len(unresolvable)} 只（源侧无数据, 不造假）")
    if unresolvable:
        print(f"  仍缺样例: {unresolvable[:10]}")
    if not rows_axdata and not rows_minute:
        return 0

    report: dict = {}
    # D07 红线：gtimg 分钟聚合不得写 canonical ETF 日K。
    # 权威 AxData 行才进 canonical；分钟聚合只补 live 层，供盘中展示，次日由正式源覆盖。
    for rows, source, table in ((rows_axdata, "axdata", args.table),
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
        if not args.dry_run else len(have) + len(rows_axdata) + len(rows_minute)
    )
    print(f"{'[dry-run] ' if args.dry_run else ''}canonical 写入后 {after} 行 "
          f"(+{len(rows_axdata)} axdata；{len(rows_minute)} 行分钟聚合只写 live), "
          f"purge={report.get('purged', 0)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
