#!/usr/bin/env python3
"""把 eltdx 权威涨跌停价回填到 `instruments.limit_up/limit_down`。

默认 dry-run；`--apply` 前自动备份。数据来自本地 eltdx 网关
（`scripts/ops/eltdx_gateway.py` 的 `/price-limits`），backend 不 import eltdx。

用法:
    backend/.venv/bin/python scripts/ops/backfill_price_limits.py
    backend/.venv/bin/python scripts/ops/backfill_price_limits.py --limit 100
    backend/.venv/bin/python scripts/ops/backfill_price_limits.py --apply
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import date, datetime
from pathlib import Path

import httpx
import polars as pl

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

from app.market_time import cn_today
from app.services.fs_utils import atomic_write_parquet

DEFAULT_GATEWAY = "http://127.0.0.1:8765"
BATCH_SIZE = 20
# 与 indicators/pipeline.py 的约定一致：limit_up >= 10000 表示当日无涨跌幅限制。
NO_LIMIT_SENTINEL = 10000.0


def to_eltdx_code(symbol: str) -> str:
    """`600519.SH` → `sh600519`；北交所 `920000.BJ` → `bj920000`。"""
    code, _, suffix = str(symbol).partition(".")
    if not suffix:
        return code
    return f"{suffix.lower()}{code}"


def normalize_limit_row(row: dict) -> dict:
    """把 eltdx 的 `no_price_limit` 转成 pipeline 认识的哨兵值。"""
    out = dict(row)
    if out.get("limit_status") == "no_price_limit":
        out["limit_up"] = NO_LIMIT_SENTINEL
        out["limit_down"] = NO_LIMIT_SENTINEL
    return out


def has_real_price(row: dict) -> bool:
    value = row.get("limit_up")
    return value is not None and 0 < float(value) < NO_LIMIT_SENTINEL


def merge_limits(
    instruments: pl.DataFrame,
    rows: list[dict],
    day: date,
) -> pl.DataFrame:
    """按 symbol 合并权威价；新值为空时保留原值，不把已有价格冲成 null。"""
    if not rows:
        return instruments
    payload = (
        pl.DataFrame(rows)
        .select(
            pl.col("symbol").cast(pl.Utf8),
            pl.col("limit_up").cast(pl.Float64).alias("_limit_up_auth"),
            pl.col("limit_down").cast(pl.Float64).alias("_limit_down_auth"),
        )
        .unique(subset=["symbol"], keep="last")
    )
    merged = instruments.join(payload, on="symbol", how="left")
    exprs = []
    for col in ("limit_up", "limit_down"):
        auth = f"_{col}_auth"
        base = pl.col(col) if col in merged.columns else pl.lit(None, dtype=pl.Float64)
        exprs.append(pl.coalesce([pl.col(auth), base]).alias(col))
    return (
        merged.with_columns(exprs)
        .drop(["_limit_up_auth", "_limit_down_auth"])
        .with_columns(pl.lit(day).cast(pl.Date).alias("as_of"))
    )


def fetch_limits(
    gateway: str,
    day: date,
    codes: list[str],
    *,
    timeout: float = 60.0,
) -> tuple[list[dict], list[str]]:
    """分批请求网关；返回 (rows, failed_codes)。单批失败不阻断其余批次。"""
    rows: list[dict] = []
    failed: list[str] = []
    with httpx.Client(timeout=timeout) as client:
        for start in range(0, len(codes), BATCH_SIZE):
            batch = codes[start : start + BATCH_SIZE]
            try:
                resp = client.get(
                    f"{gateway.rstrip('/')}/price-limits",
                    params={
                        "date": day.strftime("%Y%m%d"),
                        "codes": ",".join(to_eltdx_code(code) for code in batch),
                    },
                )
                resp.raise_for_status()
                rows.extend(normalize_limit_row(row) for row in resp.json())
            except Exception as exc:  # noqa: BLE001 — 单批失败保留其余结果
                failed.extend(batch)
                print(
                    f"[WARN] 批次 {start // BATCH_SIZE + 1} 失败 "
                    f"({len(batch)} 只): {exc}"
                )
    return rows, failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", default=DEFAULT_GATEWAY)
    parser.add_argument(
        "--date",
        default=None,
        help="交易日 YYYY-MM-DD；默认今天",
    )
    parser.add_argument("--limit", type=int, default=None, help="只处理前 N 只（冒烟）")
    parser.add_argument(
        "--symbols",
        default=None,
        help="逗号分隔的 TSP 代码，仅处理这些标的（补单只用）",
    )
    parser.add_argument("--apply", action="store_true", help="真正写盘（默认 dry-run）")
    parser.add_argument(
        "--min-coverage",
        type=float,
        default=0.95,
        help="写盘前要求的最低有价覆盖率（默认 0.95）",
    )
    parser.add_argument("--force", action="store_true", help="覆盖率不足也写盘")
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    args = parser.parse_args(argv)

    day = date.fromisoformat(args.date) if args.date else cn_today()
    path = args.data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        print(f"[ERR] 维表不存在: {path}", file=sys.stderr)
        return 2
    instruments = pl.read_parquet(path)
    # 只给可交易标的取价：退市/占位行本来就没有当日涨跌停价，计入分母会
    # 把覆盖率阈值误判成失败。
    if args.symbols:
        known = set(instruments["symbol"].cast(pl.Utf8).to_list())
        codes = [s.strip() for s in args.symbols.split(",") if s.strip() in known]
    else:
        universe = instruments
        if "is_tradable" in instruments.columns:
            tradable = instruments.filter(pl.col("is_tradable").fill_null(True))
            if not tradable.is_empty():
                universe = tradable
        codes = universe["symbol"].cast(pl.Utf8).to_list()
        if args.limit:
            codes = codes[: args.limit]
    if not codes:
        print("[ERR] 维表没有 symbol", file=sys.stderr)
        return 2

    rows, failed = fetch_limits(args.gateway, day, codes)
    resolved = {row["symbol"] for row in rows if row.get("limit_up") is not None}
    real = sum(1 for row in rows if has_real_price(row))
    no_limit = sum(1 for row in rows if row.get("limit_status") == "no_price_limit")
    coverage = len(resolved) / len(codes) if codes else 0.0
    print(
        f"date={day} 请求 {len(codes)} 只 → 已解析 {len(resolved)} 只 "
        f"({coverage:.1%})，其中真实价 {real} 只 / 无涨跌停 {no_limit} 只，"
        f"失败批次 {len(failed)} 只"
    )
    if not rows:
        print("[ERR] 网关没有返回任何权威价（检查 eltdx 网关是否在跑）", file=sys.stderr)
        return 1
    sample = [row for row in rows if has_real_price(row)][:5]
    for row in sample:
        print(
            f"  {row['symbol']}  {row.get('name') or ''}  "
            f"pre={row.get('pre_close')} up={row.get('limit_up')} "
            f"down={row.get('limit_down')} rule={row.get('limit_rule')}"
        )

    if not args.apply:
        print("[dry-run] 未写盘（确认后加 --apply）")
        return 0
    if coverage < args.min_coverage and not args.force:
        print(
            f"[ERR] 覆盖率 {coverage:.1%} < {args.min_coverage:.0%}，拒绝写盘；"
            "确认网关/日期后重试，或显式加 --force",
            file=sys.stderr,
        )
        return 1

    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, backup)
    merged = merge_limits(instruments, rows, day)
    atomic_write_parquet(merged, path)
    print(f"已写入 {path}（{merged.height} 行），备份: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
