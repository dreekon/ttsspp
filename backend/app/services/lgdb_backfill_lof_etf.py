#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 LGDB 补建 LOF 日K（写入 kline_daily）与 ETF 历史日K（写入 kline_etf_daily）。

LOF 现在也进 kline_etf_daily（2026-10-23 变更）
------------------------------------------------
原先 LOF 写 kline_daily，因为 `instruments_etf` 只有纯 ETF，LOF 被判为 "stock"。
**2026-10-23 起 383 只 LOF 已并入 `instruments_etf`**（`asset_type="etf"`），
`resolve_asset_type` 对 LOF 返回 "etf"，主体日K 已迁到 `kline_etf_daily`，
扩展字段统一到 `kline_etf_daily_ext`。

故 LOF 与 ETF 现在同表：
    LOF + ETF 2005-至今 -> 写入 kline_etf_daily
    两者的 ext           -> 写入 kline_etf_daily_ext

写入口径（与两表既有分区逐字对齐）
--------------------------------
kline_daily      : symbol, date, open, high, low, close, volume, amount
kline_etf_daily  : symbol, date, open, high, low, close, volume, amount
两者都是 **8 列**，volume 单位 = 手（LGDB 的股 ÷100 并 round）。

安全约束
--------
- 只写缺失分区；已存在的 (symbol) 行会被合并去重保留原值（keep="first"）。
- 绝不覆盖 TSP 既有行情：合并时把**新数据放后面**，去重 keep="first"。

用法
----
    python lgdb_backfill_lof_etf.py --what lof      # LOF -> kline_daily
    python lgdb_backfill_lof_etf.py --what etf      # ETF -> kline_etf_daily
    python lgdb_backfill_lof_etf.py --what all
    python lgdb_backfill_lof_etf.py --what lof --dry-run
"""
from __future__ import annotations

import argparse
import json
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx
import polars as pl

from app.services.lgdb_endpoint import LGDB_URL

STOCK_T = "kline_daily"   # 股票
ETF_T = "kline_etf_daily"   # ETF + LOF (2026-10-23 起)
# 2026-10-23: kline_fund_daily_ext 已废弃, LOF 并入 instruments_etf 后
# 其扩展字段统一走 kline_etf_daily_ext (与主体 kline_etf_daily 对齐)
ETF_EXT = "kline_etf_daily_ext"

SCHEMA = {
    "symbol": pl.Utf8,
    "date": pl.Date,
    "open": pl.Float64,
    "high": pl.Float64,
    "low": pl.Float64,
    "close": pl.Float64,
    "volume": pl.Float64,   # 手
    "amount": pl.Float64,   # 元
}

_TLS = threading.local()


def _client() -> httpx.Client:
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(20.0, read=180.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )
        _TLS.client = c
    return c


def resolve_data_dir() -> Path:
    here = Path(__file__).resolve()
    for up in here.parents:
        if (up / "data" / STOCK_T).is_dir():
            return up / "data"
    raise SystemExit("找不到 TSP data 目录")


def _index_cache_path() -> Path | None:
    """索引缓存路径 (存在才返回)；测试可 monkeypatch 本函数注入临时路径。"""
    for p in [
        Path(__file__).resolve().parents[3] / "data/.cache/lgdb_daily_index.json",
        Path("data/.cache/lgdb_daily_index.json"),
    ]:
        if p.is_file():
            return p
    return None


def load_index(max_age_days: int = 1) -> dict[str, list[str]]:
    """读 LGDB 日期索引缓存 (date → [code])，过期则重建。

    2026-10-26 修: 原实现只读不校验, 缓存是 `lgdb_daily_ext_backfill` 某次运行
    dump 的快照 (`json.dump` 后永不刷新)。本次发现它停在 20261021 —— 而
    `run()` 用索引反查「哪些 (code,date) 需要补」, 索引缺的日期一律被判为
    「不需要补」, 于是 10-22 的 366 只 ETF/LOF 日K 静默漏补 (1699 vs 1971)。
    同类受害者: `lgdb_quality_audit` / `lgdb_daily_ohlcv_backfill` 都读这份缓存。

    这里加一条兜底: 缓存 mtime 超过 max_age_days 天 → 重建。
    重建走 LGDB 全表 keys (~36s / 1994 万 key), 结果原子写回缓存。

    ⚠️ 为什么不用「缓存最新日 < 本地最新分区」判定: `kline_etf_daily` 的当日分区
    是盘中由分钟聚合写入的 (`intraday_persist` 的 `_aggregate_minute_to_daily`),
    而 LGDB 当日日K 要盘后才入库 —— 两者天然差一天, 用它当判据会导致每次运行都
    重建 (36s)。mtime 判定已足够: 回补是盘后/手动任务, 隔天的缓存必然过期。
    """
    import datetime as _dt

    path = _index_cache_path()

    idx: dict[str, list[str]] | None = None
    stale_reason = "缓存不存在"
    if path is not None:
        try:
            idx = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            idx = None
            stale_reason = f"缓存解析失败: {e}"
        else:
            mtime = _dt.datetime.fromtimestamp(path.stat().st_mtime)
            age_days = (_dt.datetime.now() - mtime).total_seconds() / 86400
            if age_days > max_age_days:
                stale_reason = f"缓存 {age_days:.1f} 天未更新 (mtime {mtime:%Y-%m-%d %H:%M})"
                idx = None

    if idx is not None:
        print(f"  复用日期索引缓存 ({len(idx):,} 天, 最新 {max(idx)})")
        return idx

    print(f"  日期索引{stale_reason} → 重建 (LGDB 日k 全表 keys, 约 36s)...")
    r = _client().get(LGDB_URL, params={"cmd": "keys", "t": "日k", "json": "1"}, timeout=600.0)
    r.raise_for_status()
    idx = {}
    for k in r.json():
        if not isinstance(k, str):
            continue
        parts = k.split(":")
        if len(parts) >= 3:
            idx.setdefault(parts[2], []).append(parts[1])
    if not idx:
        raise SystemExit("LGDB 日k keys 为空, 无法构建索引")
    print(f"  索引重建完成: {sum(len(v) for v in idx.values()):,} 条 / {len(idx):,} 天 "
          f"({min(idx)} ~ {max(idx)})")
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(idx), encoding="utf-8")
            tmp.replace(path)          # 原子替换, 避免并发读到半个文件
        except Exception as e:  # noqa: BLE001
            print(f"  索引缓存写回失败 (不影响本次运行): {e}")
    return idx


def bare_code_to_symbol(c: str) -> str:
    """裸码 -> TSP symbol（带交易所后缀）。

    ⚠️ 北交所判断**必须排在最前**：920xxx 的首位是 "9"，而 "9" 也在 "569"
    （沪市 B 股/基金码段）里，若先判 `c[0] in "569"` 会把全部北交所股票
    写成 `.SH`。2026-10-29 因此把 308 只 `920xxx.BJ` 写成了 `920xxx.SH`。

    与其余 lgdb 脚本保持同一判据（`lgdb_adj_factor_backfill` /
    `lgdb_daily_ext_backfill` / `lgdb_daily_ohlcv_backfill` /
    `lgdb_minute_backfill` / `lgdb_backfill_lof_minute`）。
    """
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"{c}.BJ"
    if c[0] in "569":
        return f"{c}.SH"
    return f"{c}.SZ"


def fetch_day(code: str, ymd: str) -> tuple[str, dict] | None:
    """拉单个 (裸码, 日期) 的 LGDB 日K。

    返回 `(LGDB 回报的裸码, 行)`，**由调用方校验裸码是否是本次请求的那只**。

    ⚠️ LGDB 的 `日k:<code>:<ymd>` 键并不保证「只回这一只」——实测该接口对
    某些裸码会回整个市场当天的所有标的。历史上 `fetch_day` 直接取 `d[0]`，
    于是"请求一只 ETF"拿回了全市场帧，全市场随后被写进 kline_etf_daily
    （2026-10-29 污染 4 个分区的直接原因）。故这里把回报的 code 一并返回，
    让 `run()` 用它做白名单过滤 —— 不要在这里静默丢弃，否则无法诊断。
    """
    try:
        r = _client().get(
            LGDB_URL, params={"cmd": "vals", "t": f"日k:{code}:{ymd}", "json": "1"}
        )
        r.raise_for_status()
        d = r.json()
    except Exception:  # noqa: BLE001
        return None
    if isinstance(d, list):
        if not d:
            return None
        # 多行时优先挑出真正是本次请求裸码的那一行
        wanted = [x for x in d if isinstance(x, dict) and str(x.get("code") or "") == code]
        d = wanted[0] if wanted else d[0]
    if not isinstance(d, dict):
        return None
    dd = str(d.get("date") or "")
    if len(dd) != 8:
        return None
    row_code = str(d.get("code") or "")
    try:
        return row_code, {
            "date": f"{dd[0:4]}-{dd[4:6]}-{dd[6:8]}",
            "open": float(d.get("open") or 0),
            "high": float(d.get("high") or 0),
            "low": float(d.get("low") or 0),
            "close": float(d.get("close") or 0),
            "volume": round(float(d.get("volume") or 0) / 100.0),
            "amount": float(d.get("amount") or 0),
        }
    except (TypeError, ValueError):
        return None


def symbols_from_ext(data_dir: Path, ext_tbl: str) -> list[str]:
    """从扩展表取 LOF/ETF 标的，**再与 ETF 维表取交集**后才返回。

    ⚠️ 不能只信 ext 表。历史的 `kline_fund_daily_ext`（2026-10-23 废弃）曾把
    308 只北交所股票误分类为"基金"，那些 symbol 一直留在 ext 表里。若直接拿
    ext 表的全部 symbol 当待补清单，这些股票就会被当作 ETF 去拉 LGDB 日K，
    连同 LGDB 回的全市场数据一起写进 `kline_etf_daily`（2026-10-29 事故）。

    以 `instruments_etf` 维表为准 —— 这也是 `resolve_asset_type` 的判定依据，
    与 TSP 全局资产分类口径一致。
    """
    raw: set[str] = set()
    for p in (data_dir / ext_tbl).glob("date=*/part.parquet"):
        try:
            raw.update(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
        except Exception:  # noqa: BLE001
            continue

    etf_dim_path = data_dir / "instruments_etf" / "instruments_etf.parquet"
    if not etf_dim_path.exists():
        # 维表缺失时宁可空手而归，也不要把 ext 里的可疑 symbol 当 ETF 写库
        print(f"  ⚠️ 缺少 ETF 维表 {etf_dim_path}，本轮不补（避免误写非 ETF 标的）",
              flush=True)
        return []
    dim: set[str] = set(
        pl.read_parquet(etf_dim_path, columns=["symbol"])["symbol"].to_list()
    )

    dropped = raw - dim
    if dropped:
        print(f"  ⚠️ ext 表有 {len(dropped)} 个 symbol 不在 ETF 维表内，已剔除"
              f"（样例 {sorted(dropped)[:5]}）", flush=True)
    return sorted(raw & dim)


def write_into(data_dir: Path, table: str, by_day: dict[str, list[dict]],
               dry_run: bool, allowed: list[str] | None = None) -> int:
    """把按日聚合的新行合并进目标表分区（既有数据优先）。

    `allowed` 是**最后一道防线**：只写白名单内的 symbol。上层已按维表+裸码双重
    校验过，这里再拦一次是为了防止将来有人复用 write_into 传进未过滤的帧
    —— 2026-10-29 的事故正是「某层以为上游已过滤」造成的。

    另注：既有分区里**已经存在的非白名单行也会被清掉**。否则污染会永久留存：
    合并逻辑是 keep="first"（旧数据优先），单靠"不写新污染"永远修不掉旧污染。
    """
    allow = set(allowed) if allowed is not None else None
    written = 0
    purged = 0
    for i, (d, rows) in enumerate(sorted(by_day.items()), 1):
        if not rows:
            continue
        new = pl.DataFrame(rows).with_columns(
            pl.col("date").str.to_date("%Y-%m-%d")
        ).select(list(SCHEMA.keys())).cast(SCHEMA)
        if allow is not None:
            new = new.filter(pl.col("symbol").is_in(list(allow)))
            if new.is_empty():
                continue
        target = data_dir / table / f"date={d}" / "part.parquet"
        if target.exists():
            old = pl.read_parquet(target)
            if old.schema.get("date") == pl.Utf8:
                old = old.with_columns(pl.col("date").str.to_date("%Y-%m-%d"))
            old = old.cast({c: SCHEMA[c] for c in SCHEMA if c in old.columns})
            if allow is not None:
                before = old.height
                old = old.filter(pl.col("symbol").is_in(list(allow)))
                purged += before - old.height
            # 既有数据优先：old 在前，keep="first"
            merged = pl.concat(
                [old.select(list(SCHEMA.keys())), new], how="vertical_relaxed"
            ).unique(subset=["symbol", "date"], keep="first").sort("symbol")
        else:
            merged = new.unique(subset=["symbol", "date"], keep="first").sort("symbol")
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            merged.write_parquet(target)
        written += merged.height
        if i % 300 == 0:
            print(f"    {table}: {i}/{len(by_day)} 天", flush=True)
    if purged:
        print(f"    🧹 清除既有分区中 {purged:,} 行非白名单数据", flush=True)
    return written


def run(data_dir: Path, kind: str, dry_run: bool) -> None:
    idx = load_index()
    # 2026-10-23: LOF 已并入 etf 维表, 主体与 ext 都走 ETF 表 → 与 etf 分支同表。
    # symbol 来源: LOF 的 ext 已在 kline_etf_daily_ext, 故两分支都从 ETF_EXT 取。
    if kind == "lof":
        syms = symbols_from_ext(data_dir, ETF_EXT)
        table = ETF_T
    else:
        syms = symbols_from_ext(data_dir, ETF_EXT)
        table = ETF_T
    print(f"[{kind}] {len(syms)} 只 -> {table}")

    # 只补目标表尚未覆盖的 (symbol,date)
    have: dict[str, set[str]] = defaultdict(set)
    for p in (data_dir / table).glob("date=*/part.parquet"):
        d = p.parent.name[5:]
        try:
            have[d].update(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
        except Exception:  # noqa: BLE001
            pass

    # 索引是 date -> [codes]，反查构建 code -> [ymd]
    tasks: list[tuple[str, str]] = []
    code_days: dict[str, list[str]] = defaultdict(list)
    for ymd, codes in idx.items():
        for c in codes:
            code_days[c].append(ymd)
    for sym in syms:
        code = sym.split(".")[0]
        for ymd in code_days.get(code, []):
            ds = f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}"
            if sym not in have.get(ds, ()):  # 已有该 symbol 的行则跳过
                tasks.append((code, ymd))
    print(f"[{kind}] 待补 (代码,日期) 组合: {len(tasks):,}")

    by_day: dict[str, list[dict]] = defaultdict(list)
    fails = 0
    mismatched = 0
    done = 0
    wanted_codes = {sym.split(".")[0] for sym in syms}
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = {pool.submit(fetch_day, c, y): (c, y) for c, y in tasks}
        for f in as_completed(futs):
            c, y = futs[f]
            try:
                got = f.result()
            except Exception:  # noqa: BLE001
                fails += 1
                continue
            if got:
                row_code, r = got
                # 第二道防线：LGDB 回报的裸码必须正是本次请求的那只。
                # 不符即丢弃 —— 否则 LGDB 回的全市场帧会被当成本标的写库。
                if row_code and row_code != c:
                    mismatched += 1
                    done += 1
                    continue
                if c not in wanted_codes:  # 理论不可达，防御性保留
                    mismatched += 1
                    done += 1
                    continue
                r["symbol"] = bare_code_to_symbol(c)
                by_day[r["date"]].append(r)
            done += 1
            if done % 50000 == 0:
                print(f"    取数 {done}/{len(tasks)} 天行={sum(len(v) for v in by_day.values()):,}", flush=True)

    if mismatched:
        print(f"[{kind}] ⚠️ 丢弃 {mismatched} 条 LGDB 回报裸码与请求不符的行"
              f"（接口返回了非请求标的，已拦截）", flush=True)

    total_rows = sum(len(v) for v in by_day.values())
    print(f"[{kind}] 取回 {total_rows:,} 行, 覆盖 {len(by_day)} 天, 失败 {fails}")
    n = write_into(data_dir, table, by_day, dry_run, allowed=syms)
    print(f"[{kind}] {'[dry-run] ' if dry_run else ''}写入 {table} 后共 {n:,} 行")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--what", choices=["lof", "etf", "all"], default="all")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    data_dir = resolve_data_dir()
    print(f"data_dir = {data_dir}")
    if a.what in ("lof", "all"):
        run(data_dir, "lof", a.dry_run)
    if a.what in ("etf", "all"):
        run(data_dir, "etf", a.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
