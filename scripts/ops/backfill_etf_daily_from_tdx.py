#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 axdata 内置 TDX 日K 补回 ETF 日K 真缺口（不造数、不删行、不覆盖）。

## 为什么用 TDX 而不是 eltdx / 分钟聚合

- **不用 eltdx**：axdata 前身即 eltdx（`README.md:37`），其 TDX 源
  `axdata.source.tdx_external` 是纯 Python 重写（`_tdx_wire`），无原生库、
  无独立 venv、无许可限制。再引入 eltdx 是重复建设。
- **不用分钟聚合**：分钟聚合的 `open` 取不到 09:25 集合竞价，实测
  508000 @ 10-15 聚合 open=1.894 而日K=1.889；且历史分钟本身在
  10-08~10-13 只有 282 只（508/180 仅 6 只），补不了。
- **TDX 日K 直接可用**：实测 86 只 × 12 个缺口日全有，且与 LGDB 口径
  逐位对齐（见下）。

## 口径换算（实测锁定，不做就会污染全部补入行）

用 2026-09-30 canonical 中 LGDB 全量 86 只做基准：

    OHLC 差 > 0.002           → 0 / 86
    volume 原值相符            → 40 / 86
    volume=round(lots) 后相符  → 86 / 86
    amount 原值相符            → 0 / 86
    amount=round(amt/1e4)*1e4 → 86 / 86

即 **LGDB 的 volume 是整数手、amount 按万元取整；TDX 是精确值**。

### 为什么统一按万元取整（2026-11-10 复核）

TSP canonical 里有 11 只（511670/511770/511820/511830/511920/511950/
512180/515160/516720/563830/511970）在 09-30 的 amount 是精确值而非万元整，
一度让人以为"低额品种不取整"。核对 axdata 源表后确认：

    axdata `daily` @ 2026-09-30: 7657 行，其中 7351 行 amount % 10000 == 0
    511670.SH: axdata 2,290,000  而 TSP 2,291,771   ← TSP 是旧数据残留
    508/180 全 80 只: 万元取整 80/80 吻合

即 **axdata/LGDB 侧一律万元取整**，TSP 那 11 只是更早的本地写入路径留下的
精确值。补数按 axdata 口径（万元整）写入，与源端一致。

顺带：北交所 920xxx 的 amount 是百元整（513,027,500 这类），量级更大时
取整粒度更粗，但 `round(amt/1e4)*1e4` 对它们同样成立（本就整除）。

## 安全约束

1. 只补 canonical 不存在的 `(symbol, date)`；已有行一律不动。
2. 白名单来自 `instruments_etf` 维表，不来自 TDX 代码表
   （`stock_codes_tdx` / `etf_codes_tdx` 都不含 508/180）。
3. 写入前把目标分区备份到 `data/integrity_backups/`。
4. 默认 dry-run；`--apply` 才写盘。
5. 不碰 `kline_etf_enriched`（需另行重算，见 `--help-enriched`）。

## 用法

    # 先看要补什么（默认 dry-run，不写盘）
    backend/.venv/bin/python scripts/ops/backfill_etf_daily_from_tdx.py \
        --coverage /tmp/etf_cov.json

    # 确认后写盘
    backend/.venv/bin/python scripts/ops/backfill_etf_daily_from_tdx.py \
        --coverage /tmp/etf_cov.json --apply

`--coverage` 来自 `audit_etf_daily_coverage.py --out`，其中
`state == "real_gap"` 的才是要补的；`no_trade` 一律跳过（无 bar 是正确状态）。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.services.table_reader import partition_parquets  # noqa: E402

TABLE = "kline_etf_daily"
AXDATA_URL = "http://127.0.0.1:8666/v1/request/stock_kline_daily_tdx"
BATCH = 30


def _dimension_symbols(data_dir: Path) -> set[str]:
    path = data_dir / "instruments_etf" / "instruments_etf.parquet"
    if not path.is_file():
        return set()
    frame = pl.read_parquet(path)
    if "is_tradable" in frame.columns:
        frame = frame.filter(pl.col("is_tradable").fill_null(True))
    return set(frame["symbol"].cast(pl.Utf8).to_list())


def _load_plan(coverage_path: Path) -> dict[str, list[str]]:
    """从覆盖审计报告取 {date: [symbol]}，只保留 real_gap。"""
    report = json.loads(coverage_path.read_text(encoding="utf-8"))
    plan: dict[str, list[str]] = {}
    for day in report.get("days") or []:
        syms = [s["symbol"] for s in day.get("symbols") or [] if s.get("state") == "real_gap"]
        if syms:
            plan[day["date"]] = syms
    return plan


_SPLIT_MIN = 3


def _fetch_batch(batch: list[str], *, timeout: float) -> tuple[list[dict] | None, str]:
    """单批请求。返回 (rows, err)；成功时 err 为空串，rows 可能为空列表。"""
    payload = json.dumps({"params": {"code": batch}}).encode()
    req = urllib.request.Request(
        AXDATA_URL, data=payload, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return None, str(exc)
    if not data.get("success"):
        return None, (data.get("error") or {}).get("message") or "success=false"
    return data.get("data") or [], ""


def _fetch_tdx(
    symbols: list[str],
    *,
    timeout: float = 300.0,
    retries: int = 4,
) -> dict[str, dict[str, dict]]:
    """TDX 日K → {symbol: {YYYY-MM-DD: row}}。

    **失败批拆半重试**（2026-11-10 修）。
    实测 30 只一批会整批超时，而同一批逐只查询全部成功 —— 只要有一只慢，
    整批 30 只都拿不到数据。旧实现重试后直接抛错，或（更早）静默 `continue`，
    两种都不好：前者因为一只慢拖垮整轮，后者会漏补且不报警。

    现在：失败批指数退避重试 → 仍失败则拆成两半各自递归 → 小到 `_SPLIT_MIN`
    只仍失败才判定为真失败，**此时中止整个补数**（宁可失败，不可静默漏补）。
    """
    out: dict[str, dict[str, dict]] = {}
    failures: list[tuple[list[str], str]] = []

    def _absorb(rows: list[dict]) -> None:
        for row in rows:
            sym = row.get("instrument_id")
            day = str(row.get("trade_time") or "")[:10]
            if sym and day:
                out.setdefault(sym, {})[day] = row

    def _run(batch: list[str], depth: int = 0) -> None:
        rows = None
        last_err = ""
        for attempt in range(retries):
            rows, last_err = _fetch_batch(batch, timeout=timeout)
            if rows is not None:
                break
            time.sleep(1.0 * (2 ** attempt))
        if rows is not None:
            _absorb(rows)
            return
        if len(batch) > _SPLIT_MIN:
            mid = len(batch) // 2
            print(f"  [info] TDX 批次 {len(batch)} 只失败（{last_err}），"
                  f"拆半重试（第 {depth + 1} 层）", file=sys.stderr, flush=True)
            _run(batch[:mid], depth + 1)
            _run(batch[mid:], depth + 1)
            return
        failures.append((batch, last_err))

    for i in range(0, len(symbols), BATCH):
        _run(symbols[i:i + BATCH])

    if failures:
        detail = "; ".join(f"{batch}: {err}" for batch, err in failures[:3])
        raise RuntimeError(
            f"TDX 取数失败 {len(failures)} 组（重试 {retries} 次并拆半后仍失败）: {detail}。"
            f"拒绝继续 —— 静默漏补比失败更危险"
        )
    return out


def _to_canonical_row(symbol: str, day: str, bar: dict) -> dict:
    """TDX 行 → canonical 8 列，按 LGDB 口径取整。

    volume: TDX 给精确手数 (如 37125.19)，LGDB 存整数手 → round。
    amount: TDX 给精确元 (如 7,040,993)，LGDB 按万元取整 → round(/1e4)*1e4。
    """
    volume = bar.get("volume")
    amount = bar.get("amount")
    return {
        "symbol": symbol,
        "date": day,
        "open": float(bar["open"]),
        "high": float(bar["high"]),
        "low": float(bar["low"]),
        "close": float(bar["close"]),
        "volume": None if volume is None else float(round(float(volume))),
        "amount": None if amount is None else float(round(float(amount) / 10000.0) * 10000),
    }


def _existing(data_dir: Path, day: str) -> set[str]:
    files = partition_parquets(data_dir / TABLE / f"date={day}")
    if not files:
        return set()
    return set(pl.read_parquet(files, columns=["symbol"])["symbol"].cast(pl.Utf8).to_list())


def _backup(data_dir: Path, days: list[str]) -> Path | None:
    if not days:
        return None
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    root = data_dir / "integrity_backups" / f"etf-gap-tdx-{stamp}"
    for day in days:
        # 备份**全部**分片：stream 命名的分区只备份 part.parquet 等于没备份。
        for src in partition_parquets(data_dir / TABLE / f"date={day}"):
            dst = root / TABLE / f"date={day}"
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst / src.name)
    return root


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--coverage", type=Path, required=True,
                    help="audit_etf_daily_coverage.py 输出的 JSON")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    ap.add_argument("--limit-days", type=int, help="只处理前 N 天（调试用）")
    args = ap.parse_args(argv)

    plan = _load_plan(args.coverage)
    if not plan:
        print("覆盖报告里没有 real_gap，无需补数")
        return 0
    if args.limit_days:
        plan = dict(sorted(plan.items())[: args.limit_days])

    universe = _dimension_symbols(args.data_dir)
    if not universe:
        print("instruments_etf 维表不可读，拒绝补数", file=sys.stderr)
        return 1

    # 白名单来自维表：TDX 代码表不含 508/180，不能用它
    plan = {d: sorted(set(s) & universe) for d, s in plan.items()}
    plan = {d: s for d, s in plan.items() if s}
    total_plan = sum(len(v) for v in plan.values())
    print(f"计划补入 {total_plan} 行 / {len(plan)} 天 / "
          f"{len({s for v in plan.values() for s in v})} 只")

    symbols = sorted({s for v in plan.values() for s in v})
    print(f"拉取 TDX 日K: {len(symbols)} 只 …", flush=True)
    tdx = _fetch_tdx(symbols)

    by_day: dict[str, list[dict]] = {}
    skipped_missing: list[tuple[str, str]] = []
    skipped_have: int = 0
    for day, syms in sorted(plan.items()):
        have = _existing(args.data_dir, day)
        rows = []
        for sym in syms:
            if sym in have:
                skipped_have += 1
                continue
            bar = tdx.get(sym, {}).get(day)
            if bar is None:
                skipped_missing.append((day, sym))
                continue
            rows.append(_to_canonical_row(sym, day, bar))
        if rows:
            by_day[day] = rows

    for day in sorted(by_day):
        seg: dict[str, int] = {}
        for r in by_day[day]:
            seg[r["symbol"][:3]] = seg.get(r["symbol"][:3], 0) + 1
        print(f"  {day}: {len(by_day[day]):3d} 行  {dict(sorted(seg.items()))}")

    total = sum(len(v) for v in by_day.values())
    print(f"\n可补 {total} 行；TDX 无数据 {len(skipped_missing)} 行；"
          f"已有跳过 {skipped_have} 行")
    if skipped_missing[:5]:
        print(f"  TDX 无数据样例: {skipped_missing[:5]}")
    if not total:
        return 0

    if not args.apply:
        print("\n[dry-run] 未写盘。确认无误后加 --apply。")
        return 0

    backup = _backup(args.data_dir, sorted(by_day))
    if backup:
        print(f"已备份到 {backup}")

    from app.services.axdata_backfill_lof_etf import write_into

    written = write_into(
        args.data_dir,
        TABLE,
        by_day,
        dry_run=False,
        keep_symbols=sorted(universe),      # 删除域=维表，不会误删 508/180
        fill_columns={"source": "tdx"},     # 溯源标记
        report=None,
    )
    print(f"\n写入完成: {written} 行（source='tdx'）")
    print("注意: kline_etf_enriched 未重算，需另行执行 enriched 重算。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
