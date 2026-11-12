#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ETF/LOF 除权因子采集（方案 B）：从 LGDB 日k 的 pre_close 反推 ex_factor。

## ⛔ 已弃用（2026-11-12）

数据源已收敛到 **axdata**，LGDB 下线。本脚本的职责由
`backend/app/services/etf_adj_factor_derive.py` 接管 —— 后者读本地
`kline_etf_daily` + `kline_etf_daily_ext`（都是 axdata 落的），不依赖外部源，
`--apply` 还会连带重算受影响标的的 enriched。

保留此文件仅供回滚，**不要重新接入调度**：`scripts/ops/etf_adj_factor_daily.sh`
已改为调用 derive。若确要回滚，注意它原先有两个独立缺陷（均已在本文件修好）：
trading venv 缺 `pydantic_settings` 导致写盘前崩溃；按 3 列取存量再写盘会删掉
流水线回填的明细列与 `source`。

## 历史背景（LGDB 时代）

## 为什么需要它

`data/adj_factor_etf/all.parquet` 由 TickFlow `tf.klines.ex_factors` 增量维护，
但只覆盖了 32 只 / 2267 只（1.4%）ETF。其余 98.6% 的 ETF 日K 从未复权 ——
一旦发生份额拆分或大比例分红，`kline_etf_enriched.close` 上就会留下价格断层，
MA/MACD/BOLL 等全部失真。

例：159558（半导体设备ETF）2026-07-09 做 3:1 份额拆分，
raw_close 4.215 → 1.546（-63.3%），此前日K 序列是一条从 4.2 直接砸到 1.5 的断崖。

## 原理（方案 B）

    ex_factor = 前一日 close / 当日 pre_close

LGDB `日k` 的 `close` 是不复权原始价，`pre_close` 是已按除权折算的昨收，
两者之比即该日的除权事件比值，与 TSP `adj_factor` 的 ex_factor 口径完全一致
（已用现有 32 行 TickFlow 值逐条反向验证，最大偏差 0.070%，属保留 4 位小数的舍入差）。

注意是**前一日close / pre_close**，不是 pre_close / 前一日close —— 后者是倒数。

## 覆盖率说明（勿误读）

采集后覆盖率约 8%，这是**正确结果不是失败**：抽 200 只 ETF 有日K（>5 条）的
占 95.5%，数据可得性没问题；覆盖率低只是因为绝大多数 ETF 在 2015~2026 年间
确实没有发生过除权事件（ETF 的份额拆分与分红本身就不常见）。

## 用法

    python3 collect_etf_adj_factor.py              # 增量采集（最近 N 年）
    python3 collect_etf_adj_factor.py --dry-run    # 只算不写
    python3 collect_etf_adj_factor.py --verify     # 校验现有表口径
    python3 collect_etf_adj_factor.py --years 11   # 回补 11 年

采集后需重算 enriched 才会生效：
    recompute_daily_symbols(repo, "etf", start=<最早事件日>, symbols=<含事件的标的>)

## 安全设计

  - 合并 keep="first"：TickFlow 已有值优先，本脚本只补缺口，不改权威数据
  - 行数守卫：合并后行数少于旧表则拒绝写入
  - 原子写盘：先写 .tmp 再 os.replace
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime
from pathlib import Path

import polars as pl

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "backend"))

from lgdb_client import LGDB_URL, LgdbClient  # noqa: E402

DATA_DIR = Path(__file__).resolve().parents[3] / "data"
ETF_INST = DATA_DIR / "instruments_etf" / "instruments_etf.parquet"
OUT = DATA_DIR / "adj_factor_etf" / "all.parquet"

# 事件判定阈值：|ex_factor - 1| > THRESH 才算除权事件。
# 校准依据（378 只 × 2026 年 28537 个日点实测）：
#   99.81% 的日点偏离 < 0.1%（报价舍入噪声）
#   0.1%~0.5% 仅 14 个点（0.05%，边缘噪声，多为月度微分红）
#   真实事件最小偏离 0.693%
# 取 0.5% 让噪声与事件两侧都不侵入。
THRESH = 0.005
# 合理性边界：单次除权比值落在 (0.01, 100) 之外视为脏数据
MIN_FACTOR, MAX_FACTOR = 0.01, 100.0


def _client() -> LgdbClient:
    return LgdbClient(LGDB_URL)


def fetch_symbol_events(cli: LgdbClient, symbol: str, start_year: int, end_year: int) -> list[tuple]:
    """按年分段拉日k，返回 [(symbol, trade_date, ex_factor)] 事件列表。

    必须按年分段：单次 vals 有 num 上限，且服务端**按日期升序返回**，
    直接拉 "*" 拿到的是最早的 N 条而不是最近的。
    """
    code = symbol.split(".")[0]
    out: list[tuple[str, date, float]] = []
    for year in range(start_year, end_year + 1):
        try:
            rows = cli.vals_prefix("日k", code, f"{year}*")
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(rows, list) or len(rows) < 2:
            continue
        for i in range(1, len(rows)):
            prev_close = rows[i - 1].get("close")
            pre_close = rows[i].get("pre_close")
            raw_date = rows[i].get("date")
            if not prev_close or not pre_close or not raw_date:
                continue
            try:
                factor = float(prev_close) / float(pre_close)
            except ZeroDivisionError:
                continue
            if not (MIN_FACTOR < factor < MAX_FACTOR):
                continue
            if abs(factor - 1.0) <= THRESH:
                continue
            try:
                d = datetime.strptime(str(raw_date), "%Y%m%d").date()
            except ValueError:
                continue
            out.append((symbol, d, round(factor, 6)))
    return out


def atomic_write(df: pl.DataFrame, out: Path) -> None:
    """写盘走 `adj_factor_store` 的唯一入口（守卫 + 原子写）。

    2026-11-07 起的崩溃就在这一行：原实现 import `app.tickflow.repository` 拿
    写者守卫，而那条 import 链会拉起 `app.config` → `pydantic_settings`，本脚本
    跑在 trading venv（有 requests、无 pydantic-settings）→ 每天写盘前
    `ModuleNotFoundError`。`adj_factor_store` 只依赖 polars，两个 venv 都能导入。

    同时这也是「窄写者」的修复点：旧实现把存量 `select` 成 3 列再写，一次落盘
    就删掉流水线回填的 5 个明细列和 `source`。合并与列对齐现在都在
    `adj_factor_store.write` 里，不丢列。
    """
    from app.services import adj_factor_store

    adj_factor_store.write(
        out, df, writer="etf_adj_factor_derive", prefer="existing",
    )


def verify_existing(cli: LgdbClient, sample: int | None = None) -> int:
    """用 LGDB 复算现有行的 ex_factor，校验口径一致性。返回异常条数。"""
    if not OUT.exists():
        print("无现有因子表，跳过校验")
        return 0
    cur = pl.read_parquet(OUT).sort(["symbol", "trade_date"])
    if sample:
        cur = cur.head(sample)
    print(f"校验现有 {cur.height} 行口径 ...")
    bad = 0
    worst = 0.0
    checked = 0
    for row in cur.iter_rows(named=True):
        sym, d0, ef = row["symbol"], row["trade_date"], row["ex_factor"]
        code = code_of(sym)
        try:
            rows = cli.vals_prefix("日k", code, f"{d0.year}*")
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(rows, list):
            continue
        idx = next(
            (i for i, x in enumerate(rows) if str(x.get("date")) == d0.strftime("%Y%m%d")),
            None,
        )
        if not idx:
            continue
        prev_close = rows[idx - 1].get("close")
        pre_close = rows[idx].get("pre_close")
        if not prev_close or not pre_close:
            continue
        calc = float(prev_close) / float(pre_close)
        dev = abs(calc - ef) / ef * 100
        worst = max(worst, dev)
        checked += 1
        if dev > 0.5:
            bad += 1
            print(f"  ✗ {sym} {d0} 现有={ef} LGDB={calc:.6f} 偏差={dev:.3f}%")
    print(f"  已校验 {checked} 条，最大偏差 {worst:.3f}%，超阈值 {bad} 条")
    return bad


def code_of(symbol: str) -> str:
    return symbol.split(".")[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只计算不写盘")
    ap.add_argument("--verify", action="store_true", help="只做口径校验")
    ap.add_argument("--years", type=int, default=11, help="回补年数（默认 11 年）")
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 只（调试用）")
    args = ap.parse_args()

    cli = _client()

    if args.verify:
        return 1 if verify_existing(cli) else 0

    if not ETF_INST.exists():
        print(f"找不到 ETF 维表: {ETF_INST}", file=sys.stderr)
        return 1

    end_year = date.today().year
    start_year = end_year - args.years + 1

    inst = pl.read_parquet(ETF_INST)
    symbols = inst["symbol"].to_list()
    if args.limit:
        symbols = symbols[: args.limit]
    print(f"ETF/LOF 池 {len(symbols)} 只，回补区间 {start_year}~{end_year}")

    existing = (
        pl.read_parquet(OUT)
        if OUT.exists()
        else pl.DataFrame(
            schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64}
        )
    )
    print(f"现有因子表 {existing.height} 行 / {existing['symbol'].n_unique() if existing.height else 0} 只")

    events: list[tuple] = []
    for i, sym in enumerate(symbols):
        events.extend(fetch_symbol_events(cli, sym, start_year, end_year))
        if (i + 1) % 300 == 0 or i + 1 == len(symbols):
            print(f"  进度 {i+1}/{len(symbols)}  累计事件 {len(events)}")

    print(f"\n采集到 {len(events)} 个除权事件")
    if not events:
        print("无事件，无需写入")
        return 0

    new = pl.DataFrame(
        {
            "symbol": [e[0] for e in events],
            "trade_date": [e[1] for e in events],
            "ex_factor": [e[2] for e in events],
        },
        schema={"symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64},
    )

    # 来源信任序：existing（provider 权威值）优先，LGDB 只补缺口。
    # 旧实现是 `existing.select([三列])` + `keep="first"` —— 那个 select 正是
    # 0-5 的窄写者缺陷：预览就已经把明细列丢掉了，后面写盘自然写不回来。
    from app.services import adj_factor_store

    new = new.with_columns(pl.lit("derived_lgdb").alias("source"))
    merged = adj_factor_store.merge(existing, new, prefer="existing")

    if merged.height < existing.height:
        print(
            f"✗ 行数守卫触发：合并后 {merged.height} < 旧表 {existing.height}，拒绝写入",
            file=sys.stderr,
        )
        return 2

    covered = merged["symbol"].n_unique()
    print(
        f"合并后 {merged.height} 行 / {covered} 只 "
        f"(新增 {merged.height - existing.height} 行 / "
        f"{covered - (existing['symbol'].n_unique() if existing.height else 0)} 只)"
    )

    if args.dry_run:
        print("[dry-run] 未写入")
        return 0

    atomic_write(merged, OUT)
    print(f"已写入 {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
