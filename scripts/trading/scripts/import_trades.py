#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺「历史成交」导出 → LGDB `资金流水` 表。

## 数据源

同花顺客户端「查询 → 历史成交」右键「保存」导出的 .xls
（实为 GBK 编码的制表符分隔文本）。表头 19 列：

    成交日期 成交时间 证券代码 证券名称 操作 成交数量 成交均价 成交金额
    合同编号 成交编号 手续费 印花税 其他杂费 发生金额 资金余额
    交易市场 交收日期 证券中文全称 真实操作

> 历史版本曾用「交割单」导入，但其 `股票余额` 列记录的是**该笔卖出之前**的
> 持仓（同日多笔卖出会拆成多条，每条都是卖出前余额），且合同编号跨标的重复，
> 无法做主键。本版改用「历史成交」，有精确成交时间与成交编号。

## 主键

`(date, seq)`，其中：
- `date` = **成交日期**（不是交收日期，后者 T+1）
- `seq`  = `{成交日期}{成交时间}{成交编号}`

为什么不用「成交编号」单独作 seq：实测有 10 个编号重复（均出现在「通用回购」
的跨日记录里，同一编号出现在两天）。加上日期+时间后全局唯一。

## 口径

- **金自来（132001）跳过**：券商闲置资金自动理财（休市转出、开盘取回），
  每天几十条「报价回购买入/终止」，与交易无关。
- `fee` = 手续费 + 印花税 + 其他杂费（本表三列独立，不重复计佣金）。
- `cash_balance` 来自「资金余额」列，可用于画资金曲线。

## 幂等

按 `(date, seq)` 主键 `mset` 覆盖；重复导入同一天不产生重复行。

## 用法

    python import_trades.py table.xls              # 导入
    python import_trades.py table.xls --dry-run    # 只看统计
    python import_trades.py table.xls --keep-jzz   # 保留金自来
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

JZZ_CODE = "132001"
SOURCE = "ths_trades"

# 本地 parquet（读侧主源）。LGDB 是备份 + 原始归档。
# 为什么本地优先: LGDB 的 keys/vals 是全库扫描（约 2000 万 key），单次查询
# 实测 45~75 秒；且每日 18:00 同步期间 stockdb 会停机 15+ 分钟，完全不可用。
# 落本地后读侧毫秒级，与 data/fund_nav/part.parquet 同架构。
LOCAL_PARQUET = Path(__file__).resolve().parents[3] / "data" / "user_trades" / "part.parquet"

# 列索引（对照表头）
C_DATE, C_TIME, C_CODE, C_NAME, C_ACTION = 0, 1, 2, 3, 4
C_QTY, C_PRICE, C_AMOUNT = 5, 6, 7
C_CONTRACT, C_TRADE_ID = 8, 9
C_FEE, C_STAMP, C_OTHER, C_CASH_AMT, C_CASH_BAL = 10, 11, 12, 13, 14
C_MARKET, C_SETTLE, C_FULLNAME = 15, 16, 17


def _f(v: str) -> float:
    try:
        return float((v or "0").replace(",", "").strip())
    except ValueError:
        return 0.0


def _parse_date(v: str) -> str | None:
    s = (v or "").strip().replace("-", "").replace("/", "")
    if len(s) != 8 or not s.isdigit():
        return None
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"


def _norm_time(v: str) -> str:
    """`09:41:32` → `094132`；缺失/全零返回 `000000`。"""
    s = (v or "").strip().replace(":", "")
    if len(s) == 6 and s.isdigit():
        return s
    return "000000"


def read_rows(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    text = None
    for enc in ("gbk", "gb18030", "utf-8-sig", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise SystemExit(f"无法解码文件: {path}")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise SystemExit("文件为空")
    return [ln.split("\t") for ln in lines]


def to_records(
    rows: list[list[str]], *, keep_jzz: bool = False
) -> tuple[list[dict], Counter]:
    stats: Counter = Counter()
    records: list[dict] = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for r in rows[1:]:  # 第 1 行是表头
        if len(r) <= C_CASH_BAL:
            stats["跳过:列数不足"] += 1
            continue
        code = r[C_CODE].strip()
        action = r[C_ACTION].strip()
        # 资金类流水（无证券代码）保留，用 CASH 占位
        if not code and action:
            code = "CASH"
            stats["资金类(无代码)"] += 1
        if not code or not action:
            stats["跳过:代码或操作为空"] += 1
            continue
        if not keep_jzz and code == JZZ_CODE:
            stats["跳过:金自来"] += 1
            continue

        d = _parse_date(r[C_DATE])
        if not d:
            stats[f"跳过:日期非法({r[C_DATE]!r})"] += 1
            continue

        tid = r[C_TRADE_ID].strip() if len(r) > C_TRADE_ID else ""
        t = _norm_time(r[C_TIME])
        # seq = 日期 + 时间 + 成交编号（成交编号单独有 10 个跨日重复）
        seq = f"{d.replace('-', '')}{t}{tid}" if tid else \
              f"{d.replace('-', '')}{t}{code}{action}{_f(r[C_QTY]):.0f}"

        fee = _f(r[C_FEE]) + _f(r[C_STAMP]) + _f(r[C_OTHER])

        records.append({
            "date": d,
            "trade_date": d,
            "code": code,
            "name": (r[C_NAME] or r[C_FULLNAME]).strip(),
            "action": action,
            "qty": _f(r[C_QTY]),
            "price": _f(r[C_PRICE]),
            "amount": _f(r[C_AMOUNT]),
            "fee": round(fee, 4),
            "cash_balance": _f(r[C_CASH_BAL]),
            "position_balance": 0.0,          # 本表无此列，置 0 不伪造
            "market": (r[C_MARKET] or "CN").strip() or "CN",
            "source": SOURCE,
            "updated_at": now,
            "seq": seq,
        })
        stats[f"操作:{action}"] += 1

    dedup: dict[tuple[str, str], dict] = {}
    for rec in records:
        dedup[(rec["date"], rec["seq"])] = rec
    if len(dedup) != len(records):
        stats["去重:主键重复"] += len(records) - len(dedup)
    return list(dedup.values()), stats


def write_local(records: list[dict]) -> int:
    """把记录并入本地 parquet（按 date+seq 去重保最新）。返回总行数。"""
    import polars as pl

    LOCAL_PARQUET.parent.mkdir(parents=True, exist_ok=True)
    new = pl.DataFrame(records, schema_overrides={
        "date": pl.Utf8, "trade_date": pl.Utf8, "code": pl.Utf8, "name": pl.Utf8,
        "action": pl.Utf8, "qty": pl.Float64, "price": pl.Float64, "amount": pl.Float64,
        "fee": pl.Float64, "cash_balance": pl.Float64, "position_balance": pl.Float64,
        "market": pl.Utf8, "source": pl.Utf8, "updated_at": pl.Utf8, "seq": pl.Utf8,
    })
    if LOCAL_PARQUET.exists():
        old = pl.read_parquet(LOCAL_PARQUET)
        merged = pl.concat([old, new], how="diagonal_relaxed")
    else:
        merged = new
    merged = merged.unique(subset=["date", "seq"], keep="last").sort(["date", "seq"])
    tmp = LOCAL_PARQUET.with_suffix(".parquet.tmp")
    merged.write_parquet(tmp)
    tmp.replace(LOCAL_PARQUET)      # 原子替换，避免读侧读到半个文件
    return merged.height


def write_lgdb(records: list[dict]) -> int:
    from lgdb_client import make_client

    entries = [
        {"table": "资金流水", "keys": [r["date"], r["seq"]],
         "value": {k: v for k, v in r.items()}}
        for r in records
    ]
    make_client().mset(entries)
    return len(entries)


def main() -> int:
    ap = argparse.ArgumentParser(description="同花顺历史成交 → LGDB 资金流水")
    ap.add_argument("xls")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-jzz", action="store_true")
    args = ap.parse_args()

    path = Path(args.xls)
    if not path.is_file():
        raise SystemExit(f"文件不存在: {path}")

    rows = read_rows(path)
    print(f"读取 {len(rows) - 1} 行（表头 {len(rows[0])} 列）")

    records, stats = to_records(rows, keep_jzz=args.keep_jzz)
    print(f"\n待写入 {len(records)} 条")
    for k, v in sorted(stats.items()):
        if not k.startswith("_dupkey"):
            print(f"  {k}: {v}")

    by_day = Counter(r["date"] for r in records)
    print(f"\n覆盖 {len(by_day)} 个交易日: {min(by_day)} ~ {max(by_day)}")
    for d in sorted(by_day)[-5:]:
        print(f"  {d}: {by_day[d]} 条")

    if args.dry_run:
        print("\n[dry-run] 未写库")
        return 0

    # 本地优先：读侧（/api/trades）用本地，LGDB 写失败不影响主链路
    total = write_local(records)
    print(f"\n✅ 本地 {LOCAL_PARQUET.relative_to(Path(__file__).resolve().parents[3])}: "
          f"共 {total} 条（本次并入 {len(records)}）")

    try:
        n = write_lgdb(records)
        print(f"✅ 已写入 LGDB `资金流水`: {n} 条")
    except Exception as e:  # noqa: BLE001 — LGDB 是备份，失败不回滚本地
        print(f"⚠️ LGDB 写入失败（本地已落盘，不影响读侧）: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
