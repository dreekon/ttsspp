#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多进程版 LGDB 日K 扩展字段回补（用于补齐 kline_daily_ext 缺口）。

为什么需要单开一个脚本
----------------------
单进程版 lgdb_daily_ext_backfill.py 在网络并发 16/24 时仍只有 ~55 req/s，
而 LGDB 实测可承受 ~300 req/s。瓶颈在 Python GIL：每个 HTTP 响应都要 json
解析 + 构造 dict，CPU 密集部分无法并行。本脚本按**日期区间切分给多个进程**，
让解析并行，从而逼近 LGDB 的实际上限。

每个进程独立跑一段日期，互不重叠；写盘按 date 分区，天然无冲突。
幂等：已存在的分区可跳过（--skip-existing，默认开），中断后重跑会续上。

用法
----
    python lgdb_ext_backfill_mp.py 2014-01-07 2026-10-20 -p 8 -w 12
    python lgdb_ext_backfill_mp.py 2014-01-07 2026-10-20 -p 8 --skip-existing
    python lgdb_ext_backfill_mp.py 2014-01-07 2026-10-20 --dry-run
"""
from __future__ import annotations

import argparse
import multiprocessing as mp
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import polars as pl

# 复用单进程脚本的实现，避免两套逻辑漂移
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lgdb_daily_ext_backfill as base  # noqa: E402


def trading_days(d0: date, d1: date) -> list[str]:
    """[d0, d1] 内的交易日 (YYYY-MM-DD)。

    优先用权威日历表；日历没覆盖到的部分（早于 2006 或晚于最近收盘日）退化为
    跳周末近似 —— 回补脚本对休市日多试一次只是白拉一个空分区，代价可接受，
    但**已经覆盖到的区间不再猜**：2026 年跳周末会把 19 个节假日当交易日。
    """
    from app.services import trading_calendar

    data_dir = Path(__file__).resolve().parents[3] / "data"
    df = trading_calendar.load(data_dir)
    out: list[str] = []
    cur = d0
    known: set[date] | None = None
    if df is not None:
        known = set(df.filter(pl.col("is_open"))["date"].to_list())
        lo, hi = df["date"].min(), df["date"].max()
    else:
        lo = hi = None

    while cur <= d1:
        if known is not None and lo is not None and hi is not None and lo <= cur <= hi:
            hit = cur in known
        else:
            hit = cur.weekday() < 5  # 日历不覆盖 → 保留旧近似
        if hit:
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def chunk(lst: list, n: int) -> list[list]:
    """把列表切成 n 段连续块（保持日期连续，利于相邻期预热）。"""
    if n <= 1:
        return [lst]
    size = (len(lst) + n - 1) // n
    return [lst[i : i + size] for i in range(0, len(lst), size)]


def worker(args_tuple):
    days, data_dir_s, workers, skip_existing = args_tuple
    data_dir = Path(data_dir_s)
    base_dir = data_dir

    # 每个进程各自加载一次 symbol 集合（每进程只付一次 ~4s）
    stock_set, etf_set = base.load_symbol_sets(data_dir)

    done = 0
    skipped = 0
    rows_total = 0
    t0 = time.time()
    for d in days:
        target = data_dir / base.TABLE / f"date={d}" / "part.parquet"
        if skip_existing and target.exists():
            skipped += 1
            continue
        ymd = d.replace("-", "")
        try:
            # 用兜底链版本: 索引缺当日键时仍能从本地日K/单键探测拿到清单。
            # 与 lgdb_daily_ext_backfill.backfill_dates 保持一致, 否则历史大回补
            # 会在同一个「索引缺当日键」上重演静默跳过的老毛病。
            codes = base.symbols_for_day_plus(d, data_dir=data_dir, log=print)
        except Exception:  # noqa: BLE001
            continue
        if not codes:
            continue

        rows: list[dict] = []
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(base.fetch_symbol_day, c, ymd) for c in codes]
            for f in as_completed(futs):
                try:
                    rows.extend(f.result())
                except Exception:  # noqa: BLE001
                    pass
        if not rows:
            continue

        import polars as pl

        # 显式指定各列类型再构造：polars 自动推断在「多数行 is_st=False、
        # 个别行为 None」时会猜成 bool 后遇到 null 崩掉。
        import polars as _pl

        df = _pl.DataFrame(
            rows,
            schema={
                "symbol": _pl.Utf8,
                "date": _pl.Utf8,
                "volume_hand": _pl.Float64,
                "source": _pl.Utf8,
                "pre_close": _pl.Float64,
                "turnover": _pl.Float64,
                "pct_chg": _pl.Float64,
                "amplitude": _pl.Float64,
                "is_st": _pl.Boolean,
                "vol_ratio": _pl.Float64,
                "total_share": _pl.Int64,
                "float_share": _pl.Int64,
                "total_mv": _pl.Int64,
                "float_mv": _pl.Int64,
                "pe_ttm": _pl.Float64,
                "pb": _pl.Float64,
            },
            strict=False,
        )
        cls_map = {s: base.classify(s, stock_set, etf_set) for s in df["symbol"].unique()}
        # 2026-10-23: kline_fund_daily_ext 已废弃, base.classify 不再返回 "fund",
        # LOF/封闭基金统一进 kline_etf_daily_ext (与主体 kline_etf_daily 对齐)。
        for kind, tbl in (
            ("stock", base.TABLE),
            ("etf", base.ETF_TABLE),
        ):
            syms = [s for s, k in cls_map.items() if k == kind]
            if not syms:
                continue
            sub = df.filter(pl.col("symbol").is_in(syms))
            base.write_partition(sub, data_dir / tbl, d)
        rows_total += len(rows)
        done += 1
    return {
        "pid": mp.current_process().name,
        "days": len(days),
        "written": done,
        "skipped": skipped,
        "rows": rows_total,
        "sec": round(time.time() - t0, 1),
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("start")
    ap.add_argument("end")
    ap.add_argument("-p", "--processes", type=int, default=8)
    ap.add_argument("-w", "--workers", type=int, default=12, help="每进程 HTTP 并发")
    ap.add_argument("--skip-existing", action="store_true", default=True)
    ap.add_argument("--overwrite", dest="skip_existing", action="store_false")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    data_dir = base.resolve_data_dir()
    print(f"data_dir = {data_dir}")
    days = trading_days(date.fromisoformat(a.start), date.fromisoformat(a.end))

    if a.skip_existing:
        before = len(days)
        days = [
            d
            for d in days
            if not (data_dir / base.TABLE / f"date={d}" / "part.parquet").exists()
        ]
        print(f"总候选 {before} 天，已存在跳过 {before - len(days)} 天，待补 {len(days)} 天")
    if not days:
        print("没有需要补的日期")
        return 0
    if a.dry_run:
        print("首尾:", days[0], days[-1])
        return 0

    parts = chunk(days, a.processes)
    print(f"切分 {len(parts)} 段, 每段约 {len(parts[0])} 天, 每段 {a.workers} 并发")

    tasks = [(p, str(data_dir), a.workers, a.skip_existing) for p in parts]
    t0 = time.time()
    totals = {"written": 0, "skipped": 0, "rows": 0}
    with mp.Pool(processes=len(parts)) as pool:
        for r in pool.imap_unordered(worker, tasks):
            print(
                f"  {r['pid']}: {r['first']}..{r['last']} "
                f"写{r['written']}天 跳{r['skipped']}天 {r['rows']}行 "
                f"{r['sec']}s",
                flush=True,
            )
            for k in totals:
                totals[k] += r[k]
    el = time.time() - t0
    print(
        f"合计: 写 {totals['written']} 天 / 跳过 {totals['skipped']} 天 / "
        f"{totals['rows']:,} 行, 用时 {el/60:.1f} 分钟 "
        f"({(totals['written']+totals['skipped'])/max(el,1e-9):.1f} 天/秒)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
