"""行级对拍：迁移验收必须能证明「只有预期的 (symbol,date) 变了」。

parity_snapshot 的 verify 是分区级（分区 sha256），只能证明「这个日期分区变了」，
不能证明「分区内只有预期的那几个标的变了」。分时口径迁移要改 1,606 对里的每一个，
分区级验收等于没验收 —— 一个分区内有 5,000 只标的，改了 3 只和改了 5,000 只都报「变了」。

本脚本补行级：对指定表按 (symbol, date) 算 close 摘要，输出可比对的 JSON。

用法:
    # 迁移前
    ./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
        --data-dir data --table kline_minute --out /tmp/rows_before.json

    # 迁移后
    ./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
        --data-dir data --table kline_minute --out /tmp/rows_after.json

    # 比对（--expect 可选：只允许这些 (symbol,date) 变化）
    ./backend/.venv/bin/python scripts/ops/parity_rows.py diff \
        --before /tmp/rows_before.json --after /tmp/rows_after.json \
        --expect /tmp/expected_keys.csv --out /tmp/rows_diff.json

只读，不写 data/ 下任何文件。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

import polars as pl  # noqa: E402

from app.services.table_reader import partition_files  # noqa: E402

# 参与摘要的列。迁移只改价格列，volume 不变；用全部价格列 + volume 能抓到
# 「价格被改但行数不变」这一种最危险的情况。
DIGEST_COLS = ("open", "high", "low", "close", "volume")


def _symbol_digest(df: pl.DataFrame) -> dict[str, str]:
    """每个 symbol 一行摘要：按 datetime 排序后拼接价格列的字节。"""
    cols = [c for c in DIGEST_COLS if c in df.columns]
    if not cols or "symbol" not in df.columns:
        return {}
    df = df.sort(["symbol", "datetime"]) if "datetime" in df.columns else df.sort("symbol")
    out: dict[str, str] = {}
    for part in df.partition_by("symbol", maintain_order=True):
        sym = part["symbol"][0]
        h = hashlib.sha256()
        for c in cols:
            vals = part[c].to_list()
            h.update(repr(vals).encode("utf-8"))
        out[str(sym)] = h.hexdigest()[:16]
    return out


def snapshot(data_dir: Path, table: str) -> dict:
    """逐分区算 symbol 级摘要。流式：一次只持有一个分区的数据。"""
    result: dict[str, dict[str, str]] = {}
    for day, files in partition_files(table, data_dir=data_dir):
        df = pl.read_parquet([str(f) for f in files])
        if df.is_empty():
            continue
        result[day] = _symbol_digest(df)
        del df
    return {"table": table, "per_day_symbol_digest": result}


def diff(before: dict, after: dict, expect: set[tuple[str, str]] | None) -> dict:
    b = before["per_day_symbol_digest"]
    a = after["per_day_symbol_digest"]

    days_added = sorted(set(a) - set(b))
    days_removed = sorted(set(b) - set(a))
    changed: set[tuple[str, str]] = set()
    for day in sorted(set(a) & set(b)):
        bs, as_ = b[day], a[day]
        for sym in set(bs) | set(as_):
            if bs.get(sym) != as_.get(sym):
                changed.add((sym, day))

    out = {
        "table": before.get("table"),
        "days_added": days_added,
        "days_removed": days_removed,
        "changed_keys": sorted([list(k) for k in changed]),
        "changed_count": len(changed),
    }
    if expect is not None:
        out["expected_count"] = len(expect)
        out["missing"] = sorted([list(k) for k in expect - changed])   # 预期变但没变
        out["unexpected"] = sorted([list(k) for k in changed - expect])  # 变了但不在预期
        out["ok"] = not out["missing"] and not out["unexpected"]
    return out


def _read_expect(path: Path) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0].strip() and row[1].strip():
                if row[0].strip().lower() == "symbol":
                    continue
                out.add((row[0].strip(), row[1].strip()))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("snapshot", help="输出行级（symbol 级）摘要快照")
    s.add_argument("--data-dir", default="data")
    s.add_argument("--table", required=True)
    s.add_argument("--out", required=True)

    d = sub.add_parser("diff", help="比对两份行级快照")
    d.add_argument("--before", required=True)
    d.add_argument("--after", required=True)
    d.add_argument("--expect", default=None, help="CSV: symbol,date 每行一条")
    d.add_argument("--out", default=None)

    args = ap.parse_args(argv)

    if args.cmd == "snapshot":
        data_dir = Path(args.data_dir).resolve()
        snap = snapshot(data_dir, args.table)
        Path(args.out).write_text(json.dumps(snap, ensure_ascii=False, sort_keys=True, indent=1),
                                  encoding="utf-8")
        print(f"{args.table}: {len(snap['per_day_symbol_digest'])} 天, "
              f"{sum(len(v) for v in snap['per_day_symbol_digest'].values())} 个 symbol·日")
        print(f"wrote {args.out}")
        return 0

    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))
    expect = _read_expect(Path(args.expect)) if args.expect else None
    res = diff(before, after, expect)
    if args.out:
        Path(args.out).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in res.items() if k != "changed_keys"},
                     ensure_ascii=False, indent=1))
    if expect is not None:
        if res.get("ok"):
            print(f"\n✓ 实际变化与预期清单完全一致（{res['changed_count']} 个 (symbol,date)）")
            return 0
        print(f"\n✗ missing {len(res['missing'])} / unexpected {len(res['unexpected'])}")
        for m in res["missing"][:10]:
            print(f"  missing:    {m[0]},{m[1]}")
        for u in res["unexpected"][:10]:
            print(f"  unexpected: {u[0]},{u[1]}")
        return 1
    return 1 if res["changed_count"] or res["days_added"] or res["days_removed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
