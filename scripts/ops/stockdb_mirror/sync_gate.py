#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交易日闸门 + 同步观测探针，部署在 Windows 采集机 (10.10.10.15) 上。

两个职责，用 --mode 切换：

    --mode gate      交易日闸门：非交易日直接退出码 3（调用方据此跳过整个更新流程）
    --mode probe     观测探针：只读地记录各分片字节数，供事后分析盘中是否有增量

## 为什么需要 gate

`.15` 上的编排器 stockdb_sync_v5.py 完全不看日期 —— 周六周日国庆照跑，
删 disable、起下载、判完成、写 ready，白耗一轮。NAS 那边虽然比对日期，
但只问「是不是今天」，不问「今天开不开市」。这层判定必须加在源头。

## 为什么需要 probe

要回答两个问题：
  1. 盘中（09:30-15:00）上游到底有没有数据可下？
  2. 如果盘中有增量，盘后那次同步会不会变快？

做法是每 N 分钟记一次各分片的「文件数 / 总字节 / .part 字节」。
只读，不触发下载、不碰任何数据文件。

## 交易日历

Windows 上没有 eltdx，也不装。日历从 Mac 的 TSP 仓库推过来，
落在 D:\\stockdb\\trading_calendar.csv，gate 用标准库 csv 读它。
文件缺失时**放行**（fail-open）——宁可在休市日白跑一次，
也不要因为日历没同步而漏掉真正的交易日。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

STOCKDB_DIR = Path(os.environ.get("STOCKDB_DIR", r"D:\stockdb"))
CALENDAR = STOCKDB_DIR / "trading_calendar.csv"
PROBE_LOG = STOCKDB_DIR / "sync_probe.log"
PROBE_JSON = STOCKDB_DIR / "sync_probe.json"
SHARDS = ("data", "data1", "data2")


def load_calendar() -> set[date] | None:
    """读交易日历，返回交易日集合。文件缺失或解析失败返回 None（调用方放行）。

    Windows 上没有 polars，所以日历以 **CSV** 形式下发（`date,is_open`），
    用标准库 csv 解析，不引入任何第三方依赖。
    """
    if not CALENDAR.exists():
        return None
    try:
        import csv

        out: set[date] = set()
        with open(CALENDAR, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                # polars 的布尔列导出成 "true"/"false"
                if str(row.get("is_open", "")).strip().lower() in ("true", "1", "yes"):
                    out.add(date.fromisoformat(row["date"][:10]))
        if not out:
            print("[warn] 日历文件为空，按放行处理", file=sys.stderr)
            return None
        return out
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 日历读取失败，按放行处理: {exc}", file=sys.stderr)
        return None


def is_trading_day(day: date) -> bool:
    """`day` 是否交易日。

    周末零成本直判。日历**没覆盖到**该日（早于最早或晚于最近收盘日）时放行 ——
    晚于最近收盘日最常见的就是「日历还没同步明天」，这时宁可白跑一次，
    也不能因为日历滞后就跳过真正的交易日。
    """
    if day.weekday() >= 5:
        return False
    days = load_calendar()
    if days is None:
        return True  # 没有日历 → 放行
    if days:
        lo, hi = min(days), max(days)
        if day < lo or day > hi:
            return True  # 日历未覆盖 → 放行（fail-open）
    return day in days


def cmd_gate(args: argparse.Namespace) -> int:
    """交易日闸门。退出码 0=放行(交易日), 3=跳过(非交易日)。"""
    day = date.fromisoformat(args.date) if args.date else date.today()
    cal = load_calendar()
    if cal is None:
        print(f"[gate] {day} 无日历文件，放行（fail-open）")
        return 0
    if is_trading_day(day):
        print(f"[gate] {day} 交易日，放行")
        return 0
    print(f"[gate] {day} 非交易日，跳过本次更新")
    return 3


def shard_stats(shard: Path) -> dict:
    """一个分片的文件数、总字节、.part 数与字节数。"""
    out = {"files": 0, "bytes": 0, "parts": 0, "part_bytes": 0, "disable": False}
    if not shard.is_dir():
        return out
    for f in shard.iterdir():
        try:
            if not f.is_file():
                continue
            size = f.stat().st_size
        except OSError:
            continue
        out["files"] += 1
        out["bytes"] += size
        if f.name.endswith(".part"):
            out["parts"] += 1
            out["part_bytes"] += size
    out["disable"] = (shard / "disable").exists()
    return out


def cmd_probe(args: argparse.Namespace) -> int:
    """记一次观测。只读，不触发任何下载。"""
    now = datetime.now()
    snap = {
        "ts": int(now.timestamp()),
        "iso": now.strftime("%Y-%m-%d %H:%M:%S"),
        "trading_day": is_trading_day(now.date()),
        "shards": {s: shard_stats(STOCKDB_DIR / s) for s in SHARDS},
    }
    snap["total_bytes"] = sum(v["bytes"] for v in snap["shards"].values())
    snap["total_parts"] = sum(v["parts"] for v in snap["shards"].values())
    snap["total_part_bytes"] = sum(v["part_bytes"] for v in snap["shards"].values())

    # JSONL 追加，一行一个样本，方便事后用 polars 直接读
    with open(PROBE_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(snap, ensure_ascii=False) + "\n")
    # 同时覆盖一份最新快照，便于 tail 观察
    PROBE_JSON.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"[probe] {snap['iso']} total={snap['total_bytes'] / 1e9:.2f}GB "
        f"parts={snap['total_parts']}({snap['total_part_bytes'] / 1e6:.1f}MB) "
        f"trading_day={snap['trading_day']}"
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """把 JSONL 观测日志汇总成「按小时看有没有增量」的结论。"""
    if not PROBE_LOG.exists():
        print("尚无观测数据")
        return 1
    rows = []
    for line in PROBE_LOG.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows.sort(key=lambda r: r["ts"])
    if len(rows) < 2:
        print(f"样本不足（{len(rows)} 条），至少需要 2 条才能看增量")
        return 1

    print(f"{'时间':<20} {'交易日':<6} {'总字节(GB)':>11} {'增量(MB)':>10} {'.part':>6}")
    print("-" * 60)
    for prev, cur in zip(rows, rows[1:]):
        delta = (cur["total_bytes"] - prev["total_bytes"]) / 1e6
        print(
            f"{cur['iso']:<20} {str(cur['trading_day']):<6} "
            f"{cur['total_bytes'] / 1e9:>11.2f} {delta:>+10.1f} {cur['total_parts']:>6}"
        )
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="交易日闸门 / 同步观测探针")
    ap.add_argument("--mode", choices=("gate", "probe", "report"), default="gate")
    ap.add_argument("--date", help="gate 模式判定哪天（YYYY-MM-DD），默认今天")
    args = ap.parse_args()
    return {"gate": cmd_gate, "probe": cmd_probe, "report": cmd_report}[args.mode](args)


if __name__ == "__main__":
    raise SystemExit(main())
