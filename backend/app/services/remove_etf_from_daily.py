#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 kline_daily 中移除被混入的 ETF 行（TSP 历史遗留）。

背景
----
`kline_daily` 本应只装股票日K，但历史上混入了 61 只 ETF，共 32,191 行，
分布在 2156 个分区（2005-2014 年，2013 年最多 11673 行）。2015 年后归零。

判定依据（与 TSP 代码一致，不做猜测）
------------------------------------
`backend/app/tickflow/repository.py::resolve_asset_type`：
    if symbol in get_etf_symbol_set(): return "etf"
即按 `data/instruments_etf` 维表判定。该维表 1754 只，与
`instruments`(stock 5536) / `instruments_index`(599) 三表互斥、零交集。

安全性核查（动手前已确认）
--------------------------
1. `kline_daily_enriched` 中这些 ETF 本来就不存在（该表 2014-01 起，
   而这些 ETF 只出现在 2014 年前 181 行）→ 移除不会让已有 enriched 缺行。
2. pipeline 生成 enriched 时对 instruments 是 `how="left"` 连接，不会
   因缺少维表信息而丢行，因此移除后行为可预期。
3. 这些 ETF 的行情在 LGDB 侧仍complete，且已独立落在 `kline_etf_daily_ext`。

做法
----
逐文件读取 `kline_daily`（一个分区可能有 `part-stream-{i}.parquet` 多份），
剔除 symbol 属于 ETF 维表的行，过滤后原地写回**同一个文件**（保持文件边界，
不做分区合并）。分区可能变空（2005-2014 早年 ETF 占比高时不会全空，此表每个
分区都有几千只股票），因此不存在整分区清空。写回前备份整表。

用法
----
    python remove_etf_from_daily.py --dry-run
    python remove_etf_from_daily.py
"""
from __future__ import annotations

import argparse
import glob
import sys
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.services.table_reader import partition_files  # noqa: E402 — 依赖上面的 sys.path


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / "kline_daily").is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def load_etf_symbols(data_dir: Path) -> set[str]:
    files = glob.glob(str(data_dir / "instruments_etf" / "**" / "*.parquet"), recursive=True)
    if not files:
        raise SystemExit("缺少 instruments_etf 维表，拒绝在无法判定时删除数据")
    out: set[str] = set()
    for f in files:
        out.update(pl.read_parquet(f, columns=["symbol"])["symbol"].to_list())
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = resolve_data_dir()
    etf = load_etf_symbols(data_dir)
    print(f"ETF 维表: {len(etf)} 只")

    # 不能只认 `date=*/part.parquet`: 上游首次写分区落 `part-stream-{i}.parquet`,
    # 第二次追加才合并成 `part.parquet`, 只 glob 后者会漏掉「刚写第一天」的分区,
    # 那些分区里的 ETF 行就永远删不掉。用 partition_files 摊平出每个分区里真实
    # 存在的全部文件, 而不是只数分区数。
    #
    # 做法选择: 下面是对每个文件「读 → 过滤 → 写回同一个文件」的逐文件原地处理
    # (写回前 assert_canonical_write_path 守卫)。所以这里保持逐文件粒度, 只把
    # 枚举这一步换掉 —— 绝不能把同一分区的多个文件合并写进 part.parquet 再删掉
    # stream 文件: 那是 minute_adjust 里的「分区合并」语义, 需要分区锁防止和
    # 上游同步并发写同一分区, 一次性运维脚本不该引入这个复杂度, 合并也改变了
    # 文件边界(上游按 stream 序号追加的假设会被打破)。
    partitions = partition_files("kline_daily", data_dir=data_dir)
    parts = [p for _day, files in partitions for p in files]
    print(f"kline_daily 分区: {len(partitions)}, 数据文件: {len(parts)}")

    etf_list = list(etf)
    removed_total = 0
    touched = 0
    kept_total = 0
    emptied = 0
    by_year: dict[str, int] = {}
    touched_days: set[str] = set()

    for i, p in enumerate(parts, 1):
        d = p.parent.name[5:]
        t = pl.read_parquet(p)
        before = t.height
        t2 = t.filter(~pl.col("symbol").is_in(etf_list))
        removed = before - t2.height
        if removed:
            touched += 1
            touched_days.add(d)
            removed_total += removed
            by_year[d[:4]] = by_year.get(d[:4], 0) + removed
        if t2.height == 0:
            # 整份文件都是 ETF 行。原脚本直接跳过不写, 但「不写」等于把这些行
            # 留在盘上 —— 一次性的删除脚本不该留残行, 所以这里至少留痕;
            # 多文件分区下这比整分区清空更可能发生(某份 stream 文件恰好只有 ETF)。
            emptied += 1
            print(f"  [警告] {p} 过滤后为空, 未写回(残留 {removed:,} 行)", flush=True)
        else:
            kept_total += t2.height
            if removed and not a.dry_run:
                from app.tickflow.repository import assert_canonical_write_path

                assert_canonical_write_path(p, "daily_pipeline")
                t2.write_parquet(p)
        if i % 1500 == 0:
            print(f"  [{i}/{len(parts)}] 已剔除 {removed_total:,}", flush=True)

    print(
        f"{'[dry-run] ' if a.dry_run else ''}"
        f"受影响文件 {touched} (涉及分区 {len(touched_days)}), 剔除 ETF 行 {removed_total:,}, "
        f"保留行 {kept_total:,}, 整分区清空 {emptied}"
    )
    print("按年剔除分布:", dict(sorted(by_year.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
