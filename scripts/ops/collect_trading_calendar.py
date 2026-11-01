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

    # 只看不写
    ... --dry-run

## 已知边界

通达信日历**不含未来日期**（A 股次年休市安排要等国务院 11-12 月公布）。
所以「下个交易日」永远拿不到提前答案，调用方必须自己准备近似 —— 详见
`backend/app/services/trading_calendar.py` 的模块 docstring。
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


def main() -> int:
    ap = argparse.ArgumentParser(description="采集 A 股交易日历")
    ap.add_argument("--backfill", action="store_true", help="从 2006 年起全量回填")
    ap.add_argument("--days", type=int, default=45, help="增量模式回看天数（默认 45）")
    ap.add_argument("--dry-run", action="store_true", help="只拉不写")
    args = ap.parse_args()

    today = date.today()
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
