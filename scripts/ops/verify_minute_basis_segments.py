"""分时口径迁移前置验证（只读）：确认跳变方向与分段锚点可定性。

背景：同一分钟分区内部存在口径混存（前段原始价、后段复权价），分区级锚点会把好数据改坏。
本脚本不改任何数据，只回答三个问题：

Q1 每个「相邻 close 跳变」的方向是什么？前段原始/后段复权，还是相反？
Q2 跳变点两侧各自的锚点（四列一致性）能否定性为「原始」或「复权」？
Q3 无法定性的跳变（时间边界噪声）有多少、在哪？

用法:
    cd /Users/admin/projects/tsp
    ./backend/.venv/bin/python scripts/ops/verify_minute_basis_segments.py \
        --data-dir data --table kline_minute --out /tmp/minute_segments.json

退出码: 0 = 全部可定性; 1 = 存在无法定性的分段（需人工看）
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

import polars as pl  # noqa: E402

from app.services.table_reader import partition_parquets, read_table  # noqa: E402

# 板块级单根跳变阈值。个股分钟级超过涨跌停幅度不可能，超了就是拼接/口径问题。
JUMP_THRESHOLD = {
    "main": 0.10,   # 沪深主板 10%
    "gem": 0.20,    # 创业板 300 / 科创 688 20%
    "star": 0.20,
    "bse": 0.30,    # 北交所 30%
}
# 四列一致性：max/min 比值上限
SPREAD_MAX = 1.015
# 等比偏离容差：低于此幅度不值得换算（落在噪声带内）
DEVIATION_MIN = 0.02


def _board(symbol: str) -> str:
    code = symbol.split(".", 1)[0]
    if code.startswith("688"):
        return "star"
    if code.startswith(("300", "301")):
        return "gem"
    if code.startswith(("920", "8", "4")):
        return "bse"
    return "main"


def _jump_threshold(symbol: str) -> float:
    return JUMP_THRESHOLD[_board(symbol)]


def _daily_ohlc(data_dir: Path, daily_table: str, day: date) -> pl.DataFrame:
    try:
        df = read_table(
            daily_table, day, day, phase="canonical",
            columns=["symbol", "open", "high", "low", "close"], data_dir=data_dir,
        )
    except Exception:  # noqa: BLE001
        return pl.DataFrame()
    return df


def _anchor(seg: pl.DataFrame, daily: pl.DataFrame) -> pl.DataFrame:
    """对一段分钟K算四列锚点。返回 symbol/_kmean/_spread。"""
    agg = seg.sort("datetime").group_by("symbol").agg(
        pl.col("open").first().alias("mo"),
        pl.col("high").max().alias("mh"),
        pl.col("low").min().alias("ml"),
        pl.col("close").last().alias("mc"),
        pl.len().alias("n"),
    )
    j = agg.join(
        daily.select(
            pl.col("symbol"),
            pl.col("open").alias("do"), pl.col("high").alias("dh"),
            pl.col("low").alias("dl"), pl.col("close").alias("dc"),
        ),
        on="symbol", how="inner",
    ).filter(
        (pl.col("do") > 0) & (pl.col("dh") > 0) & (pl.col("dl") > 0) & (pl.col("dc") > 0)
    )
    j = j.with_columns([
        (pl.col("mo") / pl.col("do")).alias("ko"),
        (pl.col("mh") / pl.col("dh")).alias("kh"),
        (pl.col("ml") / pl.col("dl")).alias("kl"),
        (pl.col("mc") / pl.col("dc")).alias("kc"),
    ])
    j = j.with_columns(
        pl.max_horizontal("ko", "kh", "kl", "kc").alias("_kmax"),
        pl.min_horizontal("ko", "kh", "kl", "kc").alias("_kmin"),
    )
    return j.with_columns(
        ((pl.col("ko") + pl.col("kh") + pl.col("kl") + pl.col("kc")) / 4).alias("_kmean"),
        (pl.col("_kmax") / pl.col("_kmin")).alias("_spread"),
    ).select(["symbol", "_kmean", "_spread", "n"])


def _classify(kmean: float, spread: float) -> str:
    """单段定性。"""
    if spread >= SPREAD_MAX:
        return "noise"          # 四列不一致：数据质量，不可换算
    if abs(kmean - 1.0) <= DEVIATION_MIN:
        return "raw"            # 已是原始价
    return "adjusted"           # 前复权，需换算


def scan_partition(part_dir: Path, daily: pl.DataFrame) -> list[dict]:
    """扫一个分区，返回每个 (symbol, 跳变点) 的分段结论。"""
    files = partition_parquets(part_dir)
    if not files:
        return []
    df = pl.read_parquet(files, columns=["symbol", "datetime", "open", "high", "low", "close"])
    if df.is_empty():
        return []
    df = df.sort(["symbol", "datetime"])
    df = df.with_columns(
        pl.col("close").shift(1).over("symbol").alias("_prev"),
        pl.col("datetime").shift(1).over("symbol").alias("_prev_dt"),
    )
    df = df.with_columns(
        pl.when((pl.col("_prev").is_not_null()) & (pl.col("_prev") > 0) & (pl.col("close") > 0))
        .then(pl.col("close") / pl.col("_prev"))
        .otherwise(None)
        .alias("_r")
    )

    out: list[dict] = []
    # 有跳变的标的：逐个分段
    for row in (
        df.filter(pl.col("_r").is_not_null())
        .with_columns(
            pl.when(pl.col("symbol").str.starts_with("688")).then(0.20)
            .when(pl.col("symbol").str.starts_with("300")).then(0.20)
            .when(pl.col("symbol").str.starts_with("301")).then(0.20)
            .when(pl.col("symbol").str.starts_with("920")).then(0.30)
            .when(pl.col("symbol").str.starts_with("8")).then(0.30)
            .when(pl.col("symbol").str.starts_with("4")).then(0.30)
            .otherwise(0.10).alias("_thr")
        )
        .filter((pl.col("_r") > 1 + pl.col("_thr")) | (pl.col("_r") < 1 - pl.col("_thr")))
        .select(["symbol", "datetime", "_r", "_thr"])
        .iter_rows(named=True)
    ):
        sym = row["symbol"]
        jump_dt = row["datetime"]
        one = df.filter(pl.col("symbol") == sym)
        before = one.filter(pl.col("datetime") < jump_dt)
        after = one.filter(pl.col("datetime") >= jump_dt)
        rec = {
            "date": part_dir.name[5:],
            "symbol": sym,
            "jump_time": jump_dt.strftime("%H:%M"),
            "ratio": round(row["_r"], 6),
            "threshold": row["_thr"],
            "before_rows": before.height,
            "after_rows": after.height,
        }
        for tag, seg in (("before", before), ("after", after)):
            if seg.height < 3:
                rec[f"{tag}_verdict"] = "too_few_rows"
                continue
            a = _anchor(seg, daily)
            if a.is_empty():
                rec[f"{tag}_verdict"] = "no_daily"
                continue
            r = a.to_dicts()[0]
            rec[f"{tag}_kmean"] = round(r["_kmean"], 6)
            rec[f"{tag}_spread"] = round(r["_spread"], 6)
            rec[f"{tag}_verdict"] = _classify(r["_kmean"], r["_spread"])
        out.append(rec)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--table", default="kline_minute")
    ap.add_argument("--daily-table", default=None, help="默认按表名推断")
    ap.add_argument("--out", default="/tmp/minute_segments.json")
    ap.add_argument("--limit", type=int, default=0, help="只扫前 N 个分区（调试用）")
    args = ap.parse_args()

    data_dir = Path(args.data_dir).resolve()
    daily_table = args.daily_table or (
        "kline_etf_daily" if args.table == "kline_etf_minute" else "kline_daily"
    )
    root = data_dir / args.table
    if not root.exists():
        print(f"ERROR: 表目录不存在 {root}", file=sys.stderr)
        return 2
    parts = sorted(p for p in root.glob("date=*") if p.is_dir())
    if args.limit:
        parts = parts[: args.limit]
    print(f"扫 {len(parts)} 个分区 ({args.table} vs {daily_table})")

    records: list[dict] = []
    for i, p in enumerate(parts, 1):
        day = date.fromisoformat(p.name[5:])
        daily = _daily_ohlc(data_dir, daily_table, day)
        if daily.is_empty():
            continue
        records.extend(scan_partition(p, daily))
        if i % 50 == 0:
            print(f"  {i}/{len(parts)} 分区, 累计 {len(records)} 个跳变")

    # 汇总
    def count(pred) -> int:
        return sum(1 for r in records if pred(r))

    dir_stats = {
        "before_raw_after_adjusted": count(
            lambda r: r.get("before_verdict") == "raw" and r.get("after_verdict") == "adjusted"),
        "before_adjusted_after_raw": count(
            lambda r: r.get("before_verdict") == "adjusted" and r.get("after_verdict") == "raw"),
        "both_raw": count(
            lambda r: r.get("before_verdict") == "raw" and r.get("after_verdict") == "raw"),
        "both_adjusted": count(
            lambda r: r.get("before_verdict") == "adjusted" and r.get("after_verdict") == "adjusted"),
        "has_noise": count(
            lambda r: "noise" in (r.get("before_verdict"), r.get("after_verdict"))),
        "undecidable": count(
            lambda r: r.get("before_verdict") in ("too_few_rows", "no_daily")
            or r.get("after_verdict") in ("too_few_rows", "no_daily")),
    }
    summary = {
        "table": args.table,
        "partitions_scanned": len(parts),
        "jumps_total": len(records),
        "direction": dir_stats,
        "by_time_bucket": {},
    }
    buckets: dict[str, int] = {}
    for r in records:
        tm = r["jump_time"]
        key = "09:31" if tm == "09:31" else ("13:00-13:01" if tm in ("13:00", "13:01") else "other")
        buckets[key] = buckets.get(key, 0) + 1
    summary["by_time_bucket"] = buckets

    Path(args.out).write_text(json.dumps({"summary": summary, "records": records},
                                         ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"\n明细 → {args.out}")

    undecidable = dir_stats["undecidable"] + dir_stats["has_noise"]
    if undecidable:
        print(f"\n⚠ {undecidable} 个跳变无法直接定性（含噪声/行数不足），需人工看 {args.out}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
