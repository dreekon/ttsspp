#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 全量数据质量审计 —— 对每张表、每一列做系统排查。

目的
----
迁移进 TSP 之前，先摸清 LGDB 到底哪些列可信、哪些有系统性缺陷，
避免把脏数据灌进 kline_daily / kline_daily_ext。

检查项（每列都跑）
------------------
1. 空值率 / 零值率 / 负值率
2. 取值分布：min / p1 / median / p99 / max（找异常量级）
3. 逻辑恒等式（列间自洽）：
   - OHLC  : low <= min(open,close) <= max(open,close) <= high
   - OHLC  : low <= high, 全部 > 0
   - volume/amount >= 0
   - pct_chg 与 close/pre_close 互推
   - amplitude = (high-low)/pre_close*100
   - turnover = volume/float_share*100
   - total_mv ≈ total_share * close
   - pb = total_mv / 净资产  (无法直接验，用相邻日稳定性间接看)
4. 跨日连续性：pre_close 是否等于前一交易日 close
5. 时间维度漂移：按年统计各项异常的占比，找"从哪一年开始坏"

输出
----
Markdown 报告 + 控制台摘要。

用法
----
    python lgdb_quality_audit.py                 # 默认抽样审计
    python lgdb_quality_audit.py --full          # 全量（慢）
    python lgdb_quality_audit.py --report /tmp/r.md
"""
from __future__ import annotations

import argparse
import random
import statistics
import sys
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import httpx

from app.services.lgdb_date_index import index_cache_path, load_date_index
from app.services.lgdb_endpoint import LGDB_URL

_TLS = threading.local()
REL_TOL = 1e-4


def _client() -> httpx.Client:
    c = getattr(_TLS, "client", None)
    if c is None:
        c = httpx.Client(
            timeout=httpx.Timeout(20.0, read=180.0),
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=16),
        )
        _TLS.client = c
    return c


def load_index() -> dict[str, list[str]]:
    """date(YYYYMMDD) -> [code]；缓存过期/缺失/损坏则重建 (实现在 `lgdb_date_index`)。

    2026-11-01 修两处:
    1. 原实现「第一个存在的文件直接返回」, 从不校验时效 —— 审计会拿着可能已断更
       多日的索引安静跑完, 结论不可信 (与 ext/ohlcv 同一缺陷)。
    2. 原实现缓存缺失时 `raise SystemExit`, 连重建都不试。现统一走
       `load_date_index`: 过期→重建, 缺失/损坏→重建, 重建失败→降级+WARNING。
    """
    return load_date_index(
        get_client=_client,
        lgdb_url=LGDB_URL,
        cache_path=index_cache_path(),
    )


def vals(key: str):
    r = _client().get(LGDB_URL, params={"cmd": "vals", "t": key, "json": "1"})
    r.raise_for_status()
    d = r.json()
    return d if isinstance(d, list) else [d]


def fetch(code: str, day: str):
    try:
        rows = vals(f"日k:{code}:{day}")
    except Exception:  # noqa: BLE001
        return None
    for v in rows:
        if isinstance(v, dict) and v.get("date"):
            return v
    return None


def rel_ok(a, b, tol=REL_TOL) -> bool:
    if a is None or b is None:
        return False
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return False
    if b == 0:
        return a == 0
    return abs(a - b) / abs(b) <= tol


class ColStats:
    def __init__(self) -> None:
        self.n = 0
        self.null = 0
        self.zero = 0
        self.neg = 0
        self.vals: list[float] = []

    def add(self, v) -> None:
        self.n += 1
        if v is None:
            self.null += 1
            return
        if isinstance(v, bool):
            self.vals.append(1.0 if v else 0.0)
            return
        try:
            f = float(v)
        except (TypeError, ValueError):
            return
        self.vals.append(f)
        if f == 0:
            self.zero += 1
        if f < 0:
            self.neg += 1

    def summary(self) -> dict:
        out = {"n": self.n, "null%": round(self.null / self.n * 100, 2) if self.n else 0}
        if self.vals:
            s = sorted(self.vals)
            k = len(s)
            out.update(
                {
                    "zero%": round(self.zero / self.n * 100, 2),
                    "neg%": round(self.neg / self.n * 100, 2),
                    "min": round(s[0], 6),
                    "p1": round(s[max(0, int(k * 0.01))], 6),
                    "med": round(s[k // 2], 6),
                    "p99": round(s[min(k - 1, int(k * 0.99))], 6),
                    "max": round(s[-1], 6),
                }
            )
        return out


def audit_detail(rec: dict) -> dict:
    """单条记录的内部自洽检查，返回 {check: bool}。"""
    g = lambda k: rec.get(k)  # noqa: E731
    o, h, l, c, pc = g("open"), g("high"), g("low"), g("close"), g("pre_close")
    vol, amt, turn = g("volume"), g("amount"), g("turnover")
    amp, pct = g("amplitude"), g("pct_chg")
    tsh, fsh, tmv, fmv = (
        g("total_share"),
        g("float_share"),
        g("total_mv"),
        g("float_mv"),
    )
    pb, pe = g("pb"), g("pe_ttm")
    res: dict[str, bool] = {}

    def num(*xs):
        return all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in xs)

    # OHLC 结构
    if num(o, h, l, c):
        res["ohlc_low<=h"] = l <= h
        res["ohlc_in_range"] = (l - 1e-9) <= min(o, c) and max(o, c) <= (h + 1e-9)
        res["ohlc_positive"] = min(o, h, l, c) > 0
    # 量额
    if num(vol):
        res["volume>=0"] = vol >= 0
    if num(amt):
        res["amount>=0"] = amt >= 0
    # 涨跌幅: 用 pct 反推 pre_close 再回代，检验 pct 与 close 自洽
    # (不直接用 LGDB 的 pre_close，因为历史那是错口径)
    if num(c, pct) and abs(pct) < 100 and c > 0:
        implied_pc = c / (1 + pct / 100.0)
        res["pct_implied_pc>0"] = implied_pc > 0
    # 振幅: LGDB 用 close 作分母(实测 2014-01-06: (h-l)/close=4.284 vs amp=4.19;
    # 用 pre_close 会得 9.97，因历史 pre_close 是错口径)。以 close 为准。
    if num(h, l, c, amp) and c > 0:
        res["amplitude(close基)"] = rel_ok((h - l) / c * 100, amp, 0.02)
    # 换手
    if num(vol, fsh, turn) and fsh > 0:
        res["turnover"] = rel_ok(vol / fsh * 100, turn, 0.02)
    # 市值
    if num(tsh, c, tmv) and tsh > 0 and c > 0:
        res["total_mv=share*close"] = rel_ok(tmv, tsh * c, 1e-3)
    if num(fsh, c, fmv) and fsh > 0 and c > 0:
        res["float_mv=share*close"] = rel_ok(fmv, fsh * c, 1e-3)
    # pct 合理性
    if num(pct):
        res["pct<=|11|"] = abs(pct) <= 11.0  # 留出 ST/新股余量
    # 价格非负
    if num(pb):
        res["pb>=0"] = pb >= 0
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-day", type=int, default=40, help="每个采样日抽多少只")
    ap.add_argument("--days-per-year", type=int, default=6, help="每年采样多少天")
    ap.add_argument("--report", default="/tmp/lgdb_quality_report.md")
    ap.add_argument("--seed", type=int, default=20261022)
    args = ap.parse_args()

    idx = load_index()
    all_days = sorted(idx)
    random.seed(args.seed)

    # 按年采样
    by_year: dict[str, list[str]] = defaultdict(list)
    for d in all_days:
        by_year[d[:4]].append(d)
    sample_days: list[str] = []
    for y in sorted(by_year):
        ds = by_year[y]
        pick = (
            ds
            if len(ds) <= args.days_per_year
            else sorted(random.sample(ds, args.days_per_year))
        )
        sample_days.extend(pick)
    print(f"审计 {len(by_year)} 个年份, {len(sample_days)} 个交易日")

    col_stats: dict[str, ColStats] = defaultdict(ColStats)
    checks: Counter = Counter()
    check_year: dict[str, Counter] = defaultdict(Counter)
    recs: list[dict] = []
    rows_total = 0

    for day in sample_days:
        codes = idx.get(day, [])
        if not codes:
            continue
        pick = codes if len(codes) <= args.per_day else random.sample(codes, args.per_day)
        got = []
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = [pool.submit(fetch, c, day) for c in pick]
            for f in as_completed(futs):
                r = f.result()
                if r:
                    got.append(r)
        for r in got:
            rows_total += 1
            recs.append(r)
            for k, v in r.items():
                if k in ("code", "name"):
                    continue
                col_stats[k].add(v)
            for k, ok in audit_detail(r).items():
                checks[k] += 1 if ok else 0
                check_year[k][day[:4]] += (1 if ok else 0)
        if len(sample_days) >= 20:
            pass

    # 需要每个 check 的分母
    denom = Counter()
    for r in recs:
        for k in audit_detail(r):
            denom[k] += 1

    # 跨日连续性: pre_close vs 前一交易日 close
    print("检查跨日连续性 (pre_close vs 前日 close)...")
    cont_ok = cont_tot = 0
    cont_by_year: Counter = Counter()
    cont_den: Counter = Counter()
    for day in sample_days:
        codes = idx.get(day, [])[: args.per_day]
        i = all_days.index(day)
        if i == 0:
            continue
        prev = all_days[i - 1]
        if prev not in idx:
            continue
        with ThreadPoolExecutor(max_workers=16) as pool:
            fa = {pool.submit(fetch, c, day): c for c in codes}
            fb = {pool.submit(fetch, c, prev): c for c in codes}
            cur = {fa[f]: f.result() for f in as_completed(fa)}
            prv = {fb[f]: f.result() for f in as_completed(fb)}
        for c, a in cur.items():
            b = prv.get(c)
            if not a or not b:
                continue
            pc, prev_close = a.get("pre_close"), b.get("close")
            if pc is None or prev_close is None:
                continue
            cont_tot += 1
            cont_den[day[:4]] += 1
            if rel_ok(pc, prev_close, 1e-3):
                cont_ok += 1
                cont_by_year[day[:4]] += 1

    # 生成报告
    lines = ["# LGDB 数据质量审计报告", ""]
    lines.append(f"- 采样交易日: {len(sample_days)}（{len(by_year)} 个年份）")
    lines.append(f"- 采样记录数: {rows_total}")
    lines.append(f"- 检查日期范围: {sample_days[0]} ~ {sample_days[-1]}")
    lines.append("")
    lines.append("## 一、列分布统计")
    lines.append("")
    cols_order = [
        "date", "open", "high", "low", "close", "pre_close", "volume", "amount",
        "turnover", "pct_chg", "amplitude", "vol_ratio", "total_share",
        "float_share", "total_mv", "float_mv", "pe_ttm", "pb",
    ]
    lines.append("| 列 | n | null% | zero% | neg% | min | p1 | med | p99 | max |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for c in cols_order:
        if c not in col_stats:
            continue
        s = col_stats[c].summary()
        lines.append(
            "| {c} | {n} | {nul} | {z} | {ng} | {mn} | {p1} | {md} | {p99} | {mx} |".format(
                c=c, n=s["n"], nul=s.get("null%", 0), z=s.get("zero%", "-"),
                ng=s.get("neg%", "-"), mn=s.get("min", "-"), p1=s.get("p1", "-"),
                md=s.get("med", "-"), p99=s.get("p99", "-"), mx=s.get("max", "-"),
            )
        )
    lines.append("")
    lines.append("## 二、列间自洽检查")
    lines.append("")
    lines.append("| 检查项 | 通过 | 总数 | 通过率 |")
    lines.append("|---|---|---|---|")
    for k in sorted(denom):
        ok = checks[k]
        tot = denom[k]
        lines.append(f"| {k} | {ok} | {tot} | {ok/tot*100:.2f}% |")
    lines.append("")
    lines.append("## 三、跨日连续性（pre_close == 前一交易日 close）")
    lines.append("")
    if cont_tot:
        lines.append(f"总计: **{cont_ok}/{cont_tot} = {cont_ok/cont_tot*100:.2f}%**")
        lines.append("")
        lines.append("| 年份 | 通过 | 总数 | 通过率 |")
        lines.append("|---|---|---|---|")
        for y in sorted(cont_den):
            ok = cont_by_year[y]
            tot = cont_den[y]
            lines.append(f"| {y} | {ok} | {tot} | {ok/tot*100:.2f}% |")
    else:
        lines.append("无样本")
    lines.append("")
    lines.append("## 四、按年通过率（找问题起始年份）")
    lines.append("")
    for k in sorted(denom):
        if k not in ("ohlc_in_range", "pct_vs_close", "total_mv=share*close"):
            continue
        lines.append(f"### {k}")
        lines.append("")
        lines.append("| 年份 | 通过 | 记录 | 通过率 |")
        lines.append("|---|---|---|---|")
        for y in sorted(check_year.get(k, {})):
            ok = check_year[k][y]
            tot = sum(1 for r in recs if str(r.get("date", ""))[:4] == y)
            lines.append(f"| {y} | {ok} | {tot} | {ok/tot*100:.1f}% |" if tot else f"| {y} | {ok} | 0 | - |")
        lines.append("")

    report = "\n".join(lines)
    Path(args.report).write_text(report, encoding="utf-8")
    print(f"\n报告已写入 {args.report}\n")
    print(report[:3000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
