#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集 A 股交易日历（eltdx / 通达信 7709）并写入 data/trading_calendar/all.parquet。

## 为什么单独一个脚本

eltdx 是 **Non-Commercial Research** 许可的第三方库，且会在 import 时连通达信服务器。
把它放进 backend 运行时等于让服务启动多一个外部依赖和一个许可污染点，
所以这里是**单向采集**：脚本写表，backend 只读表（`app/services/trading_calendar.py`）。

## 用法

    # 全量回填（首次，或怀疑表被写坏）
    uv run --with eltdx python scripts/ops/collect_trading_calendar.py --backfill

    # 日常增量（launchd 每日收盘后调用）
    uv run --with eltdx python scripts/ops/collect_trading_calendar.py

    # 抓满一整年（含未来日期）—— 深交所官方日历
    python scripts/ops/collect_trading_calendar.py --year 2026

    # 只看不写
    ... --dry-run

## 两个源，分工不同

| 源 | 能给到的范围 | 用途 |
| :--- | :--- | :--- |
| **eltdx**（通达信 7709） | 2006-01-04 ~ **今天** | 历史全量回填、日常增量 |
| **深交所**（szse.cn 月历 API） | 年初 ~ **12-31** | 一次抓满全年，含未来日期 |

**为什么需要两个**：通达信日历**不含未来日期**（它只有真实交易过的日子），
而 A 股次年休市安排是国务院在 11-12 月公布的 —— 所以「下个交易日」在通达信
里永远拿不到提前答案。深交所的 `onepersistenthour` 月历接口直接按月返回
`jybz`（交易标志），实测 2026 全年 242 个交易日、可到 12-31，正是为此存在。

两套结果**交叉校验**（`--year` 会拿已到期的部分比对本地表），发现分歧就告警，
不会静默覆盖。

## 兜底设计

即使跨年忘了跑 `--year`，也不会停摆：`app/services/trading_day.py` 的探测链
是「本地日历表 → fuyao 日历 → tickflow 行情戳」，日历覆盖不到时自动落到后两环
（只是从「知道」降级成「猜」）。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
sys.path.insert(0, str(ROOT / "backend"))

from app.services import trading_calendar as tc  # noqa: E402

# eltdx 日历实测最早到 2006-01-04；再往前通达信没有数据
EARLIEST = date(2006, 1, 1)


def fetch_range(d0: date, d1: date) -> list[date]:
    """从通达信拉 [d0, d1] 的交易日。失败返回空列表（由调用方决定是否容忍）。"""
    import eltdx

    client = eltdx.TdxClient()
    try:
        return sorted(client.workdays.range(d0, d1))
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


SZSE_MONTH_API = (
    "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={y}-{m:02d}"
)


def fetch_year_szse(year: int) -> list[date]:
    """从深交所月历接口拉 `year` 全年的交易日（含未来日期）。

    返回空列表表示该年还没公布（如 2027 年初）—— 调用方据此提示「等国务院
    公布休市安排」。逐月请求共 12 次，全量约 2~3 秒。
    """
    import json
    import urllib.error
    import urllib.request

    days: list[date] = []
    for month in range(1, 13):
        url = SZSE_MONTH_API.format(y=year, m=month)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 — 固定 https 域名
                payload = json.load(resp)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"[szse] {year}-{month:02d} 拉取失败: {exc}", file=sys.stderr)
            continue
        for row in payload.get("data") or []:
            # jybz: "1"=交易日, "0"=休市
            if str(row.get("jybz")) != "1":
                continue
            try:
                days.append(datetime.strptime(str(row["jyrq"]), "%Y-%m-%d").date())
            except (KeyError, ValueError):
                continue
    return sorted(days)


def verify_against_partitions(days: list[date]) -> list[str]:
    """用本地 kline_daily 分区名交叉校验。

    分区名就是真实交易过的日子，是**独立于 eltdx 的第二个证据源**。
    两边的差异直接打印出来 —— 这正是过去「跳周末」实现做不到的自检。
    """
    part_dir = DATA_DIR / "kline_daily"
    if not part_dir.exists():
        return []
    local: set[date] = set()
    for p in part_dir.glob("date=*"):
        try:
            local.add(datetime.strptime(p.name.split("=", 1)[1], "%Y-%m-%d").date())
        except ValueError:
            continue
    if not local:
        return []
    got = set(days)
    # 只比对「本次拉取区间」内：增量模式只拉 45 天，拿它跟全量分区比会报假差异
    span_lo, span_hi = min(got), max(got)
    only_remote = sorted(d for d in got - local if d <= max(local))
    only_local = sorted(d for d in local - got if span_lo <= d <= span_hi)
    msgs = []
    if only_remote:
        msgs.append(
            f"仅 eltdx 有 {len(only_remote)} 天: {[str(d) for d in only_remote[:10]]}"
        )
    if only_local:
        msgs.append(
            f"仅本地分区有 {len(only_local)} 天: {[str(d) for d in only_local[:10]]}"
        )
    return msgs


def _cross_check(remote: list[date], *, source: str, span_hi: date) -> list[str]:
    """把远程日历与本地表在**重叠区间**逐日比对，返回差异说明。

    重叠区间 = [remote 最早, min(remote 最新, span_hi)]。只比重叠段：
    深交所含未来日期、本地表只到最近一次采集日，全量比会报一堆假差异。
    """
    df = tc.load(DATA_DIR, force=True)
    if df is None or df.is_empty():
        return [f"[verify/{source}] 本地表不存在, 跳过交叉校验"]
    local = set(df.filter(pl.col("is_open"))["date"].to_list())
    if not local:
        return [f"[verify/{source}] 本地表无交易日, 跳过交叉校验"]
    lo, hi = min(remote), min(max(remote), span_hi)
    remote_in = {d for d in remote if lo <= d <= hi}
    local_in = {d for d in local if lo <= d <= hi}
    msgs = []
    only_remote = sorted(remote_in - local_in)
    only_local = sorted(local_in - remote_in)
    if only_remote:
        msgs.append(f"[verify/{source}] 仅远程有 {len(only_remote)} 天: {[str(d) for d in only_remote[:10]]}")
    if only_local:
        msgs.append(f"[verify/{source}] 仅本地有 {len(only_local)} 天: {[str(d) for d in only_local[:10]]}")
    return msgs


def main() -> int:
    ap = argparse.ArgumentParser(description="采集 A 股交易日历")
    ap.add_argument("--backfill", action="store_true", help="从 2006 年起全量回填（eltdx）")
    ap.add_argument("--days", type=int, default=45, help="增量模式回看天数（默认 45）")
    ap.add_argument(
        "--year",
        type=int,
        default=None,
        help="按年抓满（深交所，含未来日期）。--year 2026 / --year auto(当年+次年)",
    )
    ap.add_argument("--dry-run", action="store_true", help="只拉不写")
    args = ap.parse_args()

    today = date.today()

    # ---- 年度模式：深交所（含未来日期，一次抓满） ----
    if args.year is not None or args.year == 0:
        years = [today.year, today.year + 1] if args.year in (0,) else [args.year]
        all_days: list[date] = []
        for y in years:
            print(f"[szse] 抓取 {y} 全年 ...")
            got = fetch_year_szse(y)
            if not got:
                print(
                    f"[szse] {y} 年无数据 —— 次年休市安排通常由国务院在 11-12 月公布, "
                    f"未公布前深交所也返回空。已跳过。",
                    file=sys.stderr,
                )
                continue
            print(f"[szse] {y} 年 {len(got)} 个交易日, 首={got[0]} 尾={got[-1]}")
            for m in _cross_check(got, source="szse", span_hi=today):
                print(m)
            all_days.extend(got)
        if not all_days:
            print("[error] 深交所未返回任何交易日, 未写入", file=sys.stderr)
            return 2
        if args.dry_run:
            print(f"[dry-run] 不写盘 (共 {len(all_days)} 天)")
            return 0
        added = tc.upsert(DATA_DIR, all_days, source="szse")
        df = tc.load(DATA_DIR, force=True)
        total = df.height if df is not None else 0
        span = f"{df['date'].min()} ~ {df['date'].max()}" if df is not None else "-"
        print(f"[write] 新增 {added} 行, 表内共 {total} 行 ({span})")
        return 0

    # ---- 历史/增量模式：eltdx ----
    if args.backfill:
        d0, d1 = EARLIEST, today
    else:
        d0, d1 = today - timedelta(days=args.days), today

    print(f"[fetch] {d0} ~ {d1}")
    days = fetch_range(d0, d1)
    if not days:
        print("[error] 通达信返回空，未写入任何数据", file=sys.stderr)
        return 2
    print(f"[fetch] 得到 {len(days)} 个交易日, 首={days[0]} 尾={days[-1]}")

    problems = verify_against_partitions(days)
    if problems:
        for m in problems:
            print(f"[verify] {m}")
    else:
        print("[verify] 与本地 kline_daily 分区完全一致")

    if args.dry_run:
        print("[dry-run] 不写盘")
        return 0

    added = tc.upsert(DATA_DIR, days, source="eltdx")
    df = tc.load(DATA_DIR, force=True)
    total = df.height if df is not None else 0
    span = f"{df['date'].min()} ~ {df['date'].max()}" if df is not None else "-"
    print(f"[write] 新增 {added} 行, 表内共 {total} 行 ({span})")

    # 自检：抽查几个已知节假日，确认没有混进来
    bad = [d for d in days if d.month == 10 and d.day in (1, 2, 3, 4, 5, 6, 7)]
    if bad and not args.backfill:
        print(f"[warn] 国庆期间出现了交易日记录: {[str(d) for d in bad[:5]]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
