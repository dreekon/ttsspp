#!/usr/bin/env python3
"""用 eltdx（通达信）补回 ETF 日K 的历史缺口。不造数、不删行、不丢列。

## 为什么

LGDB 日k 自 2026-10-08 起对 508 REIT / 180 封闭基金只收录 6 只（86−6=80 只断供），
axdata 是 LGDB 的镜像因而同缺，canonical 因此在这 12 个交易日少了这 80 只。
分钟聚合补不了：10-08~10-13 的 `kline_etf_minute` 每天只有 ~282 只，
且 10-15/10-22 那两天 amount 全为 0。

eltdx 覆盖这批标的（实测 508001/180101/508017 在 10-08~10-28 均有 15 根日K），
且与 LGDB 口径**逐位一致**（508000 @ 10-15：OHLC 全同，volume_lots 37125.19 ≈ LGDB 37125 手，
amount 7040993 vs 7040000 差在 LGDB 按万取整）。

## 用法

    scripts/trading/.venv/bin/python scripts/ops/backfill_etf_daily_from_eltdx.py --dry-run
    scripts/trading/.venv/bin/python scripts/ops/backfill_etf_daily_from_eltdx.py --dates 2026-10-15 --apply

必须用 `scripts/trading/.venv` 跑（backend venv 无 eltdx，且 backend 永不 import eltdx）。

## 安全约束

- 只增不删：只对「前一交易日有、当日 canonical 没有」的品种补行，已有行一律不动。
- 白名单：只补 ETF 维表里的 508/180 码段，防「按裸码批量取数」把别的标的写进来。
- 交叉校验：每天先对**当日已存在**的同码段标的做一次 OHLC 对拍，对不上就整天跳过。
- `--apply` 前先备份目标分区到 `data/integrity_backups/`。
"""
from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def _partition_parquets(day_dir: Path) -> list[Path]:
    """单日分区内的数据文件（兼容 `part-stream-{i}.parquet` 流式落盘命名）。

    本脚本必须用 `scripts/trading/.venv` 跑（backend venv 无 eltdx），而那边没有
    `pydantic_settings` —— 所以不能 import `app.services.table_reader`。这里用
    与 `repository.partition_parquets` 相同的 glob 语义，不重复实现规则之外的东西。
    """
    if not day_dir.is_dir():
        return []
    return sorted(p for p in day_dir.glob("part*.parquet") if p.is_file())

# 缺口区间：canonical 缺 508/180 的交易日（前一交易日有、当日没有）
DEFAULT_DATES = [
    "2026-10-08", "2026-10-09", "2026-10-12", "2026-10-13", "2026-10-14",
    "2026-10-15", "2026-10-16", "2026-10-19", "2026-10-20", "2026-10-21",
    "2026-10-22", "2026-10-27",
]
TABLE = "kline_etf_daily"
ENRICHED = "kline_etf_enriched"
FAMILY_PREFIXES = ("508", "180")
BAR_COUNT = 300


def _vendor_code(symbol: str) -> str:
    """TSP symbol → 通达信全码（SH508001 / SZ180101）。"""
    code, _, suffix = symbol.partition(".")
    return f"{suffix}{code}"


def _fetch_bars(client, symbols: list[str]) -> dict[str, dict[str, object]]:
    """{symbol: {'YYYY-MM-DD': bar}}，按 50 只一批取（count=300 覆盖约 14 个月）。"""
    out: dict[str, dict[str, object]] = {}
    for i in range(0, len(symbols), 50):
        batch = symbols[i:i + 50]
        res = client.bars.get([_vendor_code(s) for s in batch], period="day", count=BAR_COUNT)
        by_code = {}
        for key, series in res.items():
            bars = series.bars if hasattr(series, "bars") else list(series)
            by_code[str(getattr(series, "code", "") or key[-6:])] = bars
        for sym in batch:
            bare = sym.split(".")[0]
            bars = by_code.get(bare)
            if not bars:
                continue
            out[sym] = {str(b.time)[:10]: b for b in bars}
    return out


def _previous_partition(data_dir: Path, day: str) -> tuple[str, set[str]] | None:
    parts = sorted(
        p for p in (data_dir / TABLE).glob("date=*")
        if _partition_parquets(p) and p.name[5:] < day
    )
    if not parts:
        return None
    prev = parts[-1]
    syms = set(pl.read_parquet(_partition_parquets(prev), columns=["symbol"])["symbol"].to_list())
    return prev.name[5:], syms


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dates", nargs="*", default=None, help="只处理这些日期（YYYY-MM-DD）")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--apply", action="store_true", help="真正写盘（先自动备份分区）")
    args = ap.parse_args()
    if not args.apply:
        args.dry_run = True
    dates = args.dates or DEFAULT_DATES
    data_dir = args.data_dir

    dim = pl.read_parquet(data_dir / "instruments_etf/instruments_etf.parquet", columns=["symbol"])
    family = {s for s in dim["symbol"].to_list() if s.split(".")[0].startswith(FAMILY_PREFIXES)}

    import eltdx  # noqa: PLC0415  只有这个脚本（trading venv）可以 import

    client = eltdx.TdxClient()
    total_plan = 0
    plans: dict[str, list[dict]] = {}

    for day in dates:
        target_files = _partition_parquets(data_dir / TABLE / f"date={day}")
        if not target_files:
            print(f"{day}: 分区不存在，跳过")
            continue
        have = set(pl.read_parquet(target_files, columns=["symbol"])["symbol"].to_list())
        prev = _previous_partition(data_dir, day)
        if prev is None:
            print(f"{day}: 找不到前一交易日分区，跳过")
            continue
        prev_day, prev_syms = prev
        # 基线取**维表码段**而不是前一交易日的品种集：缺口是连续的，
        # 拿前一交易日当基线会把 10-09 起的缺口算成「没有缺口」（污染传递）。
        # eltdx 只在真交易日返回 bar，未上市/停牌日自然取不到，不会误补。
        missing = sorted(family - have)
        if not missing:
            print(f"{day}: 无缺口（对照 {prev_day}）")
            continue

        fetched = _fetch_bars(client, missing)
        # 交叉校验：当日已有的同码段标的，OHLC 必须与 eltdx 一致
        control = sorted((have & family))[:5]
        ctrl_bars = _fetch_bars(client, control) if control else {}
        now = pl.read_parquet(target_files, missing_columns="insert")
        mismatched = []
        for sym in control:
            bar = (ctrl_bars.get(sym) or {}).get(day)
            if bar is None:
                continue
            row = now.filter(pl.col("symbol") == sym)
            if row.height == 0:
                continue
            r = row.row(0, named=True)
            for col in ("open", "high", "low", "close"):
                ours, theirs = r.get(col), getattr(bar, col, None)
                if ours is None or theirs is None:
                    continue
                if abs(float(ours) - float(theirs)) > 0.002:
                    mismatched.append((sym, col, ours, theirs))
        if mismatched:
            print(f"{day}: 对拍不一致（{len(mismatched)} 处），整天跳过 → {mismatched[:3]}")
            continue

        rows = []
        for sym in missing:
            bar = (fetched.get(sym) or {}).get(day)
            if bar is None or getattr(bar, "close", None) is None:
                continue
            vol = getattr(bar, "volume_lots", None)
            rows.append({
                "symbol": sym,
                "date": datetime.strptime(day, "%Y-%m-%d").date(),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": None if vol is None else round(float(vol), 2),
                "amount": None if getattr(bar, "amount", None) is None else float(bar.amount),
                "source": "eltdx",
            })
        got = {r["symbol"] for r in rows}
        todo = [s for s in missing if s not in got]
        print(f"{day}: 缺 {len(missing)} 只 → eltdx 取回 {len(rows)} 只"
              f"{f'，仍缺 {len(todo)} 只（{todo[:3]}…）' if todo else ''}"
              f"，对拍 {len(control)}/{len(control)} 通过")
        plans[day] = rows
        total_plan += len(rows)

    print(f"\n合计计划补入 {total_plan} 行，覆盖 {len(plans)} 个交易日")
    if not plans:
        return 0

    sample_day = sorted(plans)[0]
    for r in plans[sample_day][:3]:
        print("  样例", r)
    out = Path("/tmp/etf_gap_plan.json")
    out.write_text(pl.DataFrame([r for rows in plans.values() for r in rows]).write_json(), encoding="utf-8")
    print(f"计划明细已写入 {out}")

    if args.dry_run:
        print("\n[dry-run] 未写盘。确认无误后加 --apply。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup = data_dir / "integrity_backups" / f"etf-gap-eltdx-{stamp}"
    backup.mkdir(parents=True, exist_ok=True)
    for day in plans:
        for table in (TABLE, ENRICHED):
            for src in _partition_parquets(data_dir / table / f"date={day}"):
                dst_dir = backup / f"{table}_date={day}"
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst_dir / src.name)
    print(f"已备份到 {backup}")

    from app.tickflow.repository import DataStore, KlineRepository  # noqa: PLC0415
    repo = KlineRepository(DataStore(data_dir))
    written = 0
    for day, rows in plans.items():
        if not rows:
            continue
        frame = pl.DataFrame(rows).cast({"date": pl.Date})
        repo.append_etf_daily(frame, writer="etf_daily_pipeline")
        written += frame.height
    print(f"canonical 写入 {written} 行")
    repo.refresh_index_views()
    print("已刷新视图。下一步：重算受影响 enriched 指标。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
