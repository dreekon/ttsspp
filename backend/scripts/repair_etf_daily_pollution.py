#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重跑 kline_etf_daily 的 4 个污染分区（2026-10-20 ~ 10-23）。

移除 2026-10-29 事故写入的股票行，并从 LGDB 按 ETF/LOF 维表重拉这 4 天。

安全措施
--------
1. 默认 --dry-run：只报告将删/将写多少行，不落盘。
2. 落盘前把原分区复制到 <data>/.backup/etf-daily-repair-<ts>/。
3. 白名单 = ETF 维表 ∩ LGDB 当日返回；任一不满足即不写。
4. 只处理显式列出的 4 个日期，绝不碰其他分区。

用法
----
    python repair_etf_daily_pollution.py --dry-run
    python repair_etf_daily_pollution.py
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import httpx
import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.lgdb_backfill_lof_etf import (  # noqa: E402
    SCHEMA,
    bare_code_to_symbol,
)
from app.services.lgdb_endpoint import LGDB_URL  # noqa: E402

DATA = Path("/Users/admin/projects/tsp/data")
TABLE = "kline_etf_daily"
TARGET_DATES = ["2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23"]
BATCH = 400


def load_etf_dim() -> set[str]:
    p = DATA / "instruments_etf" / "instruments_etf.parquet"
    return set(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())


def load_index() -> dict[str, list[str]]:
    """date(YYYYMMDD) -> [裸码]，取自 LGDB 日期索引缓存。"""
    for cand in [
        DATA / ".cache" / "lgdb_daily_index.json",
    ]:
        if cand.is_file():
            return json.loads(cand.read_text())
    raise SystemExit("缺少 LGDB 日期索引缓存，先跑 lgdb_backfill_lof_etf 重建")


def fetch_day_codes(client: httpx.Client, codes: list[str], ymd: str) -> dict[str, dict]:
    """批量拉一天的日K，返回 {裸码: 行}。只保留确实回了的 code。

    走 LGDB 原生 `cmd=vals&t=日k:<裸码>:<ymd>` 协议（与
    `lgdb_backfill_lof_etf.fetch_day` 一致）。**不用桥的 POST /daily** ——
    桥是 3021，这里 LGDB_URL 是 7899 原生端口，协议不同。
    """
    out: dict[str, dict] = {}
    for i in range(0, len(codes), BATCH):
        chunk = codes[i : i + BATCH]
        for code in chunk:
            try:
                r = client.get(
                    LGDB_URL,
                    params={"cmd": "vals", "t": f"日k:{code}:{ymd}", "json": "1"},
                    timeout=30.0,
                )
                r.raise_for_status()
                d = r.json()
            except Exception:  # noqa: BLE001
                continue
            if isinstance(d, list):
                if not d:
                    continue
                # 只认回的是本次请求的裸码，防止接口回全市场
                wanted = [
                    x for x in d
                    if isinstance(x, dict) and str(x.get("code") or "") == code
                ]
                if not wanted:
                    continue
                d = wanted[0]
            if isinstance(d, dict) and str(d.get("code") or "") == code:
                out[code] = d
        print(f"    {ymd}: {min(i+BATCH, len(codes))}/{len(codes)}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dim = load_etf_dim()
    print(f"ETF 维表: {len(dim)} 只")

    idx = load_index()
    backup_dir = DATA / ".backup" / f"etf-daily-repair-{datetime.now():%Y%m%d-%H%M%S}"

    all_codes: set[str] = set()
    for d in TARGET_DATES:
        ymd = d.replace("-", "")
        codes = [c for c in idx.get(ymd, []) if bare_code_to_symbol(c) in dim]
        print(f"{d}: 索引 {len(idx.get(ymd, []))} 个，维表内 {len(codes)} 个")
        all_codes |= set(codes)

    if not all_codes:
        print("❌ 索引里这 4 天没有维表内标的，中止")
        return 1

    print(f"\n待处理标的合计: {len(all_codes)} 只")
    if not args.dry_run:
        backup_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client() as client:
        for d in TARGET_DATES:
            ymd = d.replace("-", "")
            part = DATA / TABLE / f"date={d}" / "part.parquet"
            if not part.exists():
                print(f"\n{d}: 分区不存在，跳过")
                continue

            old = pl.read_parquet(part)
            old_syms = set(old["symbol"].to_list())
            old_etf = old_syms & dim
            old_bad = old_syms - dim
            print(f"\n{d}: 现状 {old.height} 行（ETF {len(old_etf)}，非ETF {len(old_bad)}）")

            codes = [c for c in idx.get(ymd, []) if bare_code_to_symbol(c) in dim]
            rows = fetch_day_codes(client, codes, ymd)
            print(f"  LGDB 取回 {len(rows)} 只")

            if not rows:
                print("  ⚠️ 一只都没取回，保留原分区不动")
                continue

            new_rows = []
            for code, row in rows.items():
                sym = bare_code_to_symbol(code)
                if sym not in dim:  # 双保险
                    continue
                dd = str(row.get("date") or "")
                if len(dd) != 8:
                    continue
                new_rows.append({
                    "symbol": sym,
                    "date": f"{dd[0:4]}-{dd[4:6]}-{dd[6:8]}",
                    "open": float(row.get("open") or 0),
                    "high": float(row.get("high") or 0),
                    "low": float(row.get("low") or 0),
                    "close": float(row.get("close") or 0),
                    "volume": round(float(row.get("volume") or 0) / 100.0),
                    "amount": float(row.get("amount") or 0),
                })

            if not new_rows:
                print("  ⚠️ 无可写行，保留原分区不动")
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
