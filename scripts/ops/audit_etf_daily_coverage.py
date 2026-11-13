#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ETF 日K 绝对覆盖审计 —— 只读，不写任何行情数据。

## 为什么不用现有的 symbol_regression

`data_integrity` 的 `symbol_regression` 只比**相邻交易日**：

    lost = 前一交易日品种集 - 当日品种集

这个口径把两件性质完全不同的事混成一个数：

1. **当天没有成交** —— 低流动性 LOF 常见。无成交即无 bar，源端本来就不该有行，
   补进来才是造假（等于用别处的价格编一根 bar）。
2. **源端丢数** —— LGDB `日k` 表断供，同一只在前后的交易日都有，只有当天缺。

2026-11-10 用 TDX 独立源逐日验证 10 个 flag 日，结果 5 天是纯误报：

    2026-09-10 丢 34 → TDX 有 0
    2026-09-24 丢 23 → TDX 有 0
    2026-10-19 丢 22 → TDX 有 0
    2026-10-29 丢 22 → TDX 有 0
    2026-11-09 丢 22 → TDX 有 2（其余 20 只当日无成交）

所以本脚本做的是**三态判定**，不是"缺了就是问题"。

## 判定口径

期望集 = `instruments_etf` 中 `is_tradable=True` 的 symbol（分母固定，不看前一日）

对每个缺失的 (symbol, date)：

    TDX 当日有 bar          → real_gap     真缺口，可补
    TDX 当日无 bar          → no_trade     当日无成交，不补
    TDX 查不到该标的        → unverified   无法判定，人工复核

## 用法

    backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py --days 30
    backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py \
        --start 2026-10-01 --end 2026-11-09 --out /tmp/etf_cov.json

默认只读；`--out` 写 JSON 报告（不是行情数据）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.table_reader import partition_parquets  # noqa: E402

TABLE = "kline_etf_daily"
AXDATA_URL = "http://127.0.0.1:8666/v1/request/stock_kline_daily_tdx"
BATCH = 30
# 批量 30 只时 axdata 偶发超时（2026-11-10 实测 30 只里 30 只全部失败，
# 逐只查询则全部成功）。降批 + 失败批再拆半重试，避免把"超时"误判成
# "取数失败"而掩盖真缺口。
_SPLIT_MIN = 3


def _dimension_symbols(data_dir: Path) -> set[str]:
    """维表可交易 ETF/LOF。分母必须固定，不能取前一交易日品种集。"""
    path = data_dir / "instruments_etf" / "instruments_etf.parquet"
    if not path.is_file():
        return set()
    frame = pl.read_parquet(path)
    if "is_tradable" in frame.columns:
        frame = frame.filter(pl.col("is_tradable").fill_null(True))
    return set(frame["symbol"].cast(pl.Utf8).to_list())


def _partition_symbols(files: list[Path]) -> set[str]:
    if not files:
        return set()
    return set(pl.read_parquet(files, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())


def _trading_days(data_dir: Path, start: date, end: date) -> list[str]:
    """以 canonical 分区为准；没有分区的日子不臆测开闭市。"""
    root = data_dir / TABLE
    if not root.is_dir():
        return []
    out = []
    for part in sorted(root.glob("date=*")):
        # 只数目录会把「建了目录还没落文件」算成一天；只认 part.parquet 又会漏掉
        # stream 命名的交易日。按 partition_parquets 判定「有数据」。
        if not partition_parquets(part):
            continue
        day = part.name[5:]
        try:
            d = date.fromisoformat(day)
        except ValueError:
            continue
        if start <= d <= end:
            out.append(day)
    return out


def _fetch_batch(batch: list[str], *, timeout: float) -> dict[str, set[str]] | None:
    """单批 TDX 查询。成功返回 {symbol: {date}}（可能为空 dict），失败返回 None。"""
    payload = json.dumps({"params": {"code": batch}}).encode()
    req = urllib.request.Request(
        AXDATA_URL, data=payload, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    if not data.get("success"):
        return None
    out: dict[str, set[str]] = {}
    for row in data.get("data") or []:
        sym = row.get("instrument_id")
        ts = str(row.get("trade_time") or "")[:10]
        if sym and ts:
            out.setdefault(sym, set()).add(ts)
    return out


def _tdx_days(
    symbols: list[str],
    *,
    timeout: float = 300.0,
    retries: int = 4,
) -> tuple[dict[str, set[str]], set[str]]:
    """TDX 日K → ({symbol: {YYYY-MM-DD}}, failed_symbols)。

    **失败必须显式返回，不能静默当成"该标的没有数据"**（2026-11-10 修）。
    旧实现里批量请求失败直接 `continue`，那些标的不在结果里，审计就会把
    "取数失败"误判成 `unverified`，更糟的是可能把**真缺口**掩盖成
    `unverified`，让 `real_gap == 0` 变成假阴性。

    失败批按指数退避重试；重试仍失败的标的进入 `failed`，由调用方
    在报告里单列，绝不与 `no_trade` 混同。
    """
    out: dict[str, set[str]] = {}
    failed: set[str] = set()

    def _run(batch: list[str], depth: int = 0) -> None:
        """查一批；失败则拆半递归，最小到 _SPLIT_MIN 只。"""
        got = None
        for attempt in range(retries):
            got = _fetch_batch(batch, timeout=timeout)
            if got is not None:
                break
            time.sleep(1.0 * (2 ** attempt))
        if got is not None:
            for sym, days in got.items():
                out.setdefault(sym, set()).update(days)
            # 批次成功但某标的完全无行：确实没有日K（新上市/长期停牌），
            # 记为"查过且无数据"，与 fetch_failed 区分。
            for sym in batch:
                out.setdefault(sym, set())
            return
        if len(batch) > _SPLIT_MIN:
            mid = len(batch) // 2
            print(f"  [info] TDX 批次 {len(batch)} 只失败，拆半重试 "
                  f"({depth + 1} 层)", file=sys.stderr)
            _run(batch[:mid], depth + 1)
            _run(batch[mid:], depth + 1)
            return
        print(f"  [warn] TDX {batch} 重试 {retries} 次仍失败，"
              f"记为 fetch_failed（不参与 real_gap 判定）", file=sys.stderr)
        failed.update(batch)

    for i in range(0, len(symbols), BATCH):
        _run(symbols[i:i + BATCH])
    return out, failed


def audit(
    data_dir: Path,
    days: list[str],
    *,
    use_tdx: bool = True,
) -> dict:
    expected = _dimension_symbols(data_dir)
    if not expected:
        return {"ok": False, "error": "instruments_etf 维表不可读或为空"}

    missing_by_day: dict[str, list[str]] = {}
    present_counts: dict[str, int] = {}
    for day in days:
        have = _partition_symbols(partition_parquets(data_dir / TABLE / f"date={day}"))
        present_counts[day] = len(have)
        gap = sorted(expected - have)
        if gap:
            missing_by_day[day] = gap

    candidates = sorted({s for gap in missing_by_day.values() for s in gap})
    tdx: dict[str, set[str]] = {}
    fetch_failed: set[str] = set()
    if use_tdx and candidates:
        print(f"查询 TDX 日K: {len(candidates)} 只 / {len(missing_by_day)} 天 …", flush=True)
        tdx, fetch_failed = _tdx_days(candidates)

    result_days = []
    totals = Counter()
    for day in sorted(missing_by_day):
        rows = []
        for sym in missing_by_day[day]:
            if not use_tdx:
                state = "unverified"
            elif sym in fetch_failed:
                state = "fetch_failed"
            elif sym not in tdx:
                state = "unverified"
            elif day in tdx[sym]:
                state = "real_gap"
            else:
                state = "no_trade"
            rows.append({"symbol": sym, "state": state})
            totals[state] += 1
        seg = Counter()
        for r in rows:
            if r["state"] == "real_gap":
                s = r["symbol"]
                seg[s[:3]] += 1
        result_days.append({
            "date": day,
            "present": present_counts[day],
            "expected": len(expected),
            "missing": len(rows),
            "real_gap": sum(1 for r in rows if r["state"] == "real_gap"),
            "no_trade": sum(1 for r in rows if r["state"] == "no_trade"),
            "unverified": sum(1 for r in rows if r["state"] == "unverified"),
            "fetch_failed": sum(1 for r in rows if r["state"] == "fetch_failed"),
            "real_gap_by_segment": dict(seg),
            "symbols": rows,
        })

    return {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "table": TABLE,
        "expected_symbols": len(expected),
        "days": result_days,
        "totals": dict(totals),
        "real_gap_rows": totals["real_gap"],
        "fetch_failed_symbols": sorted(fetch_failed),
    }


def _print_report(report: dict) -> None:
    if not report.get("ok"):
        print(f"审计失败: {report.get('error')}", file=sys.stderr)
        return
    print(f"\n期望品种(维表 is_tradable): {report['expected_symbols']}")
    print(f"{'日期':12s} {'有':>5s} {'缺':>4s} {'真缺口':>6s} {'无成交':>6s} "
          f"{'未验证':>6s} {'取数失败':>8s}  码段")
    for d in report["days"]:
        seg = ",".join(f"{k}×{v}" for k, v in sorted(d["real_gap_by_segment"].items()))
        print(f"{d['date']:12s} {d['present']:5d} {d['missing']:4d} "
              f"{d['real_gap']:6d} {d['no_trade']:6d} {d['unverified']:6d} "
              f"{d['fetch_failed']:8d}  {seg}")
    t = report["totals"]
    print(f"\n合计: 真缺口 {t.get('real_gap', 0)} 行 / 无成交 {t.get('no_trade', 0)} 行 "
          f"/ 未验证 {t.get('unverified', 0)} 行 / 取数失败 {t.get('fetch_failed', 0)} 行")
    if report.get("fetch_failed_symbols"):
        print(f"⚠ 取数失败标的 {len(report['fetch_failed_symbols'])} 只："
              f"{report['fetch_failed_symbols'][:5]} … "
              f"—— 必须重跑，不能当作 no_trade")
    if t.get("real_gap"):
        print("→ 真缺口可用 stock_kline_daily_tdx 补；无成交不得补（无 bar 是正确状态）。")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--start", help="YYYY-MM-DD（含）")
    ap.add_argument("--end", help="YYYY-MM-DD（含）")
    ap.add_argument("--days", type=int, default=30, help="未给 start 时回看自然日数")
    ap.add_argument("--no-tdx", action="store_true", help="不查 TDX，只算缺失（全部 unverified）")
    ap.add_argument("--out", type=Path, help="JSON 报告输出路径（不写行情数据）")
    args = ap.parse_args(argv)

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = (date.fromisoformat(args.start) if args.start
             else end - timedelta(days=args.days))
    days = _trading_days(args.data_dir, start, end)
    if not days:
        print(f"{start} ~ {end} 无 canonical 分区", file=sys.stderr)
        return 1

    print(f"审计区间 {days[0]} ~ {days[-1]}（{len(days)} 个有分区的交易日）", flush=True)
    report = audit(args.data_dir, days, use_tdx=not args.no_tdx)
    _print_report(report)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
