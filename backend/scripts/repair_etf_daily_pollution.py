#!/usr/bin/env python3
"""重跑 kline_etf_daily 的 4 个污染分区（2026-10-20 ~ 10-23）。

移除 2026-10-29 事故写入的股票行，并从 AxData `daily` 按 ETF/LOF 维表重拉这 4 天。

安全措施
--------
1. 默认 --dry-run：只报告将删/将写多少行，不落盘。
2. 落盘前把原分区复制到 <data>/.backup/etf-daily-repair-<ts>/。
3. 白名单 = ETF 维表 ∩ AxData 当日返回；任一不满足即不写。
4. 只处理显式列出的 4 个日期，绝不碰其他分区。

数据源（2026-11-14 起）
----------------------
原实现直连 LGDB `日k:<裸码>:<ymd>`（7899 原生端口，一天数百次请求）。
改为 AxData `daily` 一次按日窗口查询：`vol` 已是手，**不做 ÷100**；
只保留维表内标的，与 `daily_from_rows` 的 symbol 归一同口径。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.plugins.axdata.client import AxDataClient
from app.plugins.axdata.mapping import daily_from_rows, date_to_vendor

DATA = Path("/Users/admin/projects/tsp/data")
TABLE = "kline_etf_daily"
TARGET_DATES = ["2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23"]
# 与 `plugins.axdata.provider._DAILY_FIELDS` 一致（`vol_unit` 决定 `norm_vol` 是否放行）
QUERY_FIELDS = ["ts_code", "trade_date", "open", "high", "low", "close", "vol", "amount", "vol_unit"]
SCHEMA = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,  # 手（AxData 原值，不 ÷100）
    "amount": pl.Float64,  # 元
}


def load_etf_dim() -> set[str]:
    p = DATA / "instruments_etf" / "instruments_etf.parquet"
    return set(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())


def fetch_day(client: AxDataClient, day: str, dim: set[str]) -> list[dict]:
    """拉一天的 AxData 日K，只保留维表内标的。

    只认 `daily_from_rows` 归一后的 symbol，并在维表内二次过滤 —— 维表是
    `resolve_asset_type` 的判据，也是「该表合法品种」的唯一定义（2026-10-29
    事故里 308 只北交所股票就是绕过了这一步写进来的）。
    """
    vendor_day = date_to_vendor(date.fromisoformat(day))
    rows: list[dict] = []
    for page in client.query_paged(
        "daily",
        fields=QUERY_FIELDS,
        start_date=vendor_day,
        end_date=vendor_day,
    ):
        rows.extend(page)
    if not rows:
        return []
    frame = daily_from_rows(rows, asset_type="etf").filter(
        pl.col("symbol").is_in(list(dim))
        & (pl.col("date").dt.strftime("%Y-%m-%d") == day)
    )
    if frame.is_empty():
        return []
    return frame.with_columns(pl.col("date").dt.strftime("%Y-%m-%d")).to_dicts()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dim = load_etf_dim()
    print(f"ETF 维表: {len(dim)} 只")

    backup_dir = DATA / ".backup" / f"etf-daily-repair-{datetime.now():%Y%m%d-%H%M%S}"

    client = AxDataClient()
    try:
        fetched = {d: fetch_day(client, d, dim) for d in TARGET_DATES}
    finally:
        client.close()

    all_symbols: set[str] = set()
    for d in TARGET_DATES:
        print(f"{d}: AxData 维表内 {len(fetched[d])} 个")
        all_symbols |= {r["symbol"] for r in fetched[d]}

    if not all_symbols:
        print("❌ AxData 这 4 天没有维表内标的，中止")
        return 1

    print(f"\n待处理标的合计: {len(all_symbols)} 只")
    if not args.dry_run:
        backup_dir.mkdir(parents=True, exist_ok=True)

    for d in TARGET_DATES:
        part = DATA / TABLE / f"date={d}" / "part.parquet"
        if not part.exists():
            print(f"\n{d}: 分区不存在，跳过")
            continue

        old = pl.read_parquet(part)
        old_syms = set(old["symbol"].to_list())
        old_etf = old_syms & dim
        old_bad = old_syms - dim
        print(f"\n{d}: 现状 {old.height} 行（ETF {len(old_etf)}，非ETF {len(old_bad)}）")

        new_rows = fetched[d]
        print(f"  AxData 取回 {len(new_rows)} 只")

        if not new_rows:
            print("  ⚠️ 一只都没取回，保留原分区不动")
            continue

        new = (
            pl.DataFrame(new_rows)
            .with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
            .select(list(SCHEMA.keys()))
            .cast(SCHEMA)
            .unique(subset=["symbol"], keep="first")
            .sort("symbol")
        )
        # 既有分区里的**合法 ETF 行**优先保留（口径一致，不重算覆盖）
        keep_old = (
            old.filter(pl.col("symbol").is_in(list(dim)))
            .select([c for c in SCHEMA if c in old.columns])
        )
        if keep_old.schema.get("date") == pl.Utf8:
            keep_old = keep_old.with_columns(
                pl.col("date").str.to_date("%Y-%m-%d")
            )
        keep_old = keep_old.cast({c: SCHEMA[c] for c in keep_old.columns})
        merged = (
            pl.concat([keep_old, new], how="vertical_relaxed")
            .unique(subset=["symbol", "date"], keep="first")
            .sort("symbol")
        )

        removed = old.height - len(old_etf)
        added = merged.height - len(old_etf)
        print(f"  → 目标 {merged.height} 行（删除 {removed} 行污染，新增 {added} 行补漏）")

        if args.dry_run:
            continue

        from app.tickflow.repository import assert_canonical_write_path

        assert_canonical_write_path(part, "etf_daily_pipeline")
        shutil.copy2(part, backup_dir / f"date={d}.parquet")
        merged.write_parquet(part)
        print(f"  ✅ 已写入（原文件备份至 {backup_dir.name}）")

    if args.dry_run:
        print("\n[dry-run] 未落盘。去掉 --dry-run 执行。")
    else:
        print(f"\n备份目录: {backup_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
