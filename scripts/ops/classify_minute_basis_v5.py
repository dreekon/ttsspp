#!/usr/bin/env python3
"""分时口径混存检测器 v5（只读）：三态逐根定性 + 整段/尾盘/竞价三类归型。

方案: docs/plan-2026-11-13-minute-basis-fix-v5.md §2 §3 §4 §5 §7.2
plan.json 契约: docs/contract-2026-11-13-minute-basis-v5-plan-schema.md

背景: `data/kline_minute` 同一分区内混存两种价格口径 —— 原始价与"前复权价"。
以 `kline_daily`（原始价）为锚点:

    当日原始价 = 当日前复权价 × P_after(day)
    P_after(day) = ∏_{t > day} ex_factor(t) = total_factor / cum_factor(day)

所以修复动作是**乘** `P_after`，不是除。方向写反会把 16 万根数据改坏 1.3–1.5 倍。

逐根三态（eps = max(0.5% × daily.close, 0.011)）:

    raw_ok = low - eps <= close <= high + eps
    adj_ok = low - eps <= close × P <= high + eps
    R = raw_ok and not adj_ok   确定原始价
    A = adj_ok and not raw_ok   确定前复权，需乘 P
    U = raw_ok and adj_ok       不可分辨
    N = neither                 噪声

三类形态:
- A 整段前复权: 整段四列锚点 kmean×P≈1、spread<1.015、完整交易日、n_R==0；
- B 尾盘后缀: 第一根 A 起后缀无 R，前 3 根全 R、后 3 根全 A、边界比值≈1/P；
- C 集合竞价根: A 根只出现在 09:30 / 13:00，且数值守卫通过。

判不准一律记 residual，不进入可修清单（宁可漏改，不可改坏）。

输出字段口径（容易混，先看这里）:
- `n_rows`        = 该 symbol·日 的分钟总根数（契约定义）
- `n_changed`     = 实际要乘 P 的根数（A=全段；B=n_A；C=竞价根数）
- `n_candidate_hits` = `/tmp/minute_out_of_range.json` 里该 symbol·日 的 5% 硬越界根数
  （方案 §7.2 的 162,457 / 264 / 178 / 182 用的是这个口径，不是 n_rows）
- CSV 的 `n_rows` 列取 `n_candidate_hits`，与方案 §7.2 的根数逐项对得上。

用法:
    backend/.venv/bin/python scripts/ops/classify_minute_basis_v5.py \
        --data-dir data --table kline_minute \
        --candidates /tmp/minute_out_of_range.json \
        --out /tmp/minute_basis_v5_plan.json \
        --expect-out /tmp/expected_v5.csv \
        --residual-out /tmp/residual_v5.csv

只读 data/，不写任何数据文件。退出码: 0 正常; 2 输入缺失。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import subprocess
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

import polars as pl  # noqa: E402

from app.services.minute_adjust import _load_factor_frames  # noqa: E402
from app.services.table_reader import partition_parquets  # noqa: E402

# ---- 阈值（方案附录 A，改这里前先改方案） ----
HARD_HIT = 0.05          # 召回: 分钟 close 偏离日K [low, high] 的相对幅度
ENVELOPE_REL = 0.005     # 逐根包络: 0.5% × daily.close
ENVELOPE_ABS = 0.011     # 逐根包络绝对下限（低价股一个价位）
FACTOR_MIN = 0.02        # 因子显著下限 |P-1|
ENRICHED_TOL = 0.005     # P 与 daily.close/enriched.close 的交叉校验
A_MIN_ROWS = 100
A_FIRST_TIME = "09:35"
A_LAST_TIME = "14:55"
A_SPREAD_MAX = 1.015
A_ANCHOR_TOL = 0.025
B_START_TIME = "14:30"
B_MAX_ROWS = 30
B_EDGE_ROWS = 3
B_EDGE_TOL = 0.03
C_TIMES = ("09:30", "13:00")
C_MAX_ROWS = 2
C_RAW_RATIO = 0.95
C_0930_TOL = 0.04
C_1300_TOL = 0.01

MATCH = "match"   # 命中该形态
FAIL = "fail"     # 形态适用但守卫失败
NA = "na"         # 形态不适用（没有 A 根等）


def _table_names(minute_table: str) -> tuple[str, str | None, str]:
    """由分钟表名推断 (日K表, 前复权日K表, 资产类型)。"""
    if minute_table == "kline_etf_minute":
        return "kline_etf_daily", None, "etf"
    return "kline_daily", "kline_daily_enriched", "stock"


def _baseline_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO,
            capture_output=True, text=True, timeout=5, check=False,
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def _load_candidates(path: Path) -> dict[str, dict[str, int]]:
    """候选 JSON {symbol: [[date, time, close, low, high, volume], ...]} → {date: {symbol: n}}。

    n 是该 symbol·日的硬越界根数，作为 `n_candidate_hits`（方案 §7.2 的根数口径）。
    """
    raw = json.loads(path.read_text())
    out: dict[str, dict[str, int]] = defaultdict(dict)
    for symbol, rows in raw.items():
        for row in rows:
            day = str(row[0])
            out[day][str(symbol)] = out[day].get(str(symbol), 0) + 1
    return dict(out)


def _compute_p_after(
    pairs: list[tuple[str, date]], data_dir: Path, asset_type: str
) -> dict[tuple[str, date], float]:
    """P_after = total / cum(day)，复用 minute_adjust 的因子帧（方案 §5.2）。"""
    if not pairs:
        return {}
    fs, total = _load_factor_frames(data_dir, asset_type)
    if fs.is_empty():
        return {pair: 1.0 for pair in pairs}
    frame = pl.DataFrame(
        {"symbol": [p[0] for p in pairs], "_d": [p[1] for p in pairs]}
    ).unique()
    frame = (
        frame.sort(["symbol", "_d"])
        .join_asof(
            fs, left_on="_d", right_on="trade_date", by="symbol",
            strategy="backward", check_sortedness=False,
        )
        .join(total, on="symbol", how="left")
        .with_columns(
            (pl.col("total").fill_null(1.0) / pl.col("cum").fill_null(1.0)).alias("p_after")
        )
    )
    return {
        (r["symbol"], r["_d"]): r["p_after"]
        for r in frame.select("symbol", "_d", "p_after").iter_rows(named=True)
    }


def _read_day(
    data_dir: Path, table: str, day: str, symbols: list[str], columns: list[str]
) -> pl.DataFrame:
    """读单日分区并按 symbol 过滤。分区文件枚举走 partition_parquets。"""
    files = partition_parquets(data_dir / table / f"date={day}")
    if not files:
        return pl.DataFrame()
    df = pl.read_parquet([str(f) for f in files], columns=columns)
    return df.filter(pl.col("symbol").is_in(symbols))


def _dedupe_minute(df: pl.DataFrame) -> pl.DataFrame:
    """合并多文件分区后按 (symbol, datetime) 去重，规则同方案 §6.4。

    `maintain_order=True` 不能省：polars 的 `unique` 默认不保序，去重后行序会被打乱，
    首根/末根时间、B 类边界索引全部错位（实测首根变成 11:18）。
    """
    return (
        df.sort(["symbol", "datetime"])
        .unique(subset=["symbol", "datetime"], keep="last", maintain_order=True)
    )


def _labels(rows: list[dict], daily: dict, p: float, eps: float) -> list[str]:
    low, high = daily["low"], daily["high"]
    out: list[str] = []
    for row in rows:
        c = row["close"]
        raw_ok = (low - eps) <= c <= (high + eps)
        adj_ok = (low - eps) <= (c * p) <= (high + eps)
        if raw_ok and not adj_ok:
            out.append("R")
        elif adj_ok and not raw_ok:
            out.append("A")
        elif raw_ok and adj_ok:
            out.append("U")
        else:
            out.append("N")
    return out


def _check_a(
    rec: dict, rows: list[dict], labels: list[str], times: list[str], p: float
) -> tuple[str, str | None, str | None]:
    """A 类：整段四列锚点 + 逐根反证。A 是整段判据，恒适用。"""
    daily = rec["_daily"]
    mo, mc = rows[0]["open"], rows[-1]["close"]
    mh = max(r["high"] for r in rows)
    ml = min(r["low"] for r in rows)
    ratios = [mo / daily["open"], mh / daily["high"], ml / daily["low"], mc / daily["close"]]
    kmean = sum(ratios) / 4.0
    spread = max(ratios) / min(ratios)
    rec.update(mo=mo, mh=mh, ml=ml, mc=mc, kmean=kmean, spread=spread)

    if times[0] > A_FIRST_TIME:
        return FAIL, "a_incomplete_first_too_late", f"首根 {times[0]} 晚于 {A_FIRST_TIME}"
    if times[-1] < A_LAST_TIME:
        return FAIL, "a_incomplete_last_too_early", f"末根 {times[-1]} 早于 {A_LAST_TIME}"
    if len(rows) < A_MIN_ROWS:
        return FAIL, "pattern_not_recognized", f"整段仅 {len(rows)} 根，不足 {A_MIN_ROWS}"
    if spread >= A_SPREAD_MAX:
        return FAIL, "a_spread_too_wide", f"四列 spread={spread:.4f} >= {A_SPREAD_MAX}"
    if abs(kmean * p - 1.0) > A_ANCHOR_TOL:
        return FAIL, "a_kmean_mismatch", f"kmean×P={kmean * p:.4f} 偏离 1 超过 {A_ANCHOR_TOL}"
    if labels.count("R") > 0:
        return FAIL, "a_has_raw_row", f"整段含 {labels.count('R')} 根确定的原始价"
    return MATCH, None, None


def _check_b(
    rec: dict, rows: list[dict], labels: list[str], times: list[str], p: float
) -> tuple[str, str | None, str | None]:
    """B 类：尾盘连续后缀。first_A 即边界。

    没有 A 根时返回 NA（不适用），不能和「有 A 根但守卫失败」混为一谈 ——
    否则零 A 根的日会被当成 B 命中（实测 689009.SH 2026-08-06 就是这么错的）。
    """
    first_a = labels.index("A") if "A" in labels else None
    if first_a is None:
        return NA, None, None
    suffix = labels[first_a:]
    tail = suffix[:B_EDGE_ROWS]
    prefix = labels[max(0, first_a - B_EDGE_ROWS):first_a]
    n_a = labels.count("A")
    rec.update(first_A=first_a, boundary_time=times[first_a], n_suffix=len(suffix))

    if times[first_a] < B_START_TIME:
        return FAIL, "pattern_not_recognized", f"首根 A 在 {times[first_a]}，早于 {B_START_TIME}"
    if first_a < B_EDGE_ROWS:
        return FAIL, "b_prefix_not_raw", "边界前不足 3 根"
    if n_a > B_MAX_ROWS:
        return FAIL, "pattern_not_recognized", f"后缀 {n_a} 根，超过 {B_MAX_ROWS}"
    if "R" in suffix:
        return FAIL, "b_suffix_has_raw", "边界后含确定的原始价根"
    if not all(x == "R" for x in prefix):
        return FAIL, "b_prefix_not_raw", "边界前 3 根不全是原始价"
    if not all(x == "A" for x in tail):
        return FAIL, "b_suffix_not_adj", "边界后 3 根不全是前复权价"
    ratio = rows[first_a]["close"] / rows[first_a - 1]["close"]
    if abs(ratio * p - 1.0) > B_EDGE_TOL:
        return FAIL, "b_boundary_ratio_bad", f"边界比值×P={ratio * p:.4f} 偏离 1 超过 {B_EDGE_TOL}"
    return MATCH, None, None


def _check_c(
    rec: dict, rows: list[dict], labels: list[str], times: list[str], p: float
) -> tuple[str, str | None, str | None]:
    """C 类：集合竞价根。只认 09:30 / 13:00。没有 A 根时返回 NA。"""
    auction = [i for i, label in enumerate(labels) if label == "A"]
    if not auction:
        return NA, None, None
    rec.update(auction_times=[times[i] for i in auction])
    n = len(rows)
    if any(times[i] not in C_TIMES for i in auction):
        return FAIL, "c_bad_time", "A 根不在 09:30 / 13:00"
    if len(auction) > C_MAX_ROWS:
        return FAIL, "c_too_many", f"竞价 A 根 {len(auction)} 根，超过 {C_MAX_ROWS}"
    if labels.count("R") < C_RAW_RATIO * n:
        return FAIL, "pattern_not_recognized", "确定的原始价根不足 95%"
    if labels.count("N") > 0:
        return FAIL, "pattern_not_recognized", f"含 {labels.count('N')} 根噪声"

    # 13:00 优先对 11:30（1%）；11:30 缺失时退回 09:30 对日K open（4%）
    close_1130 = next((r["close"] for r, t in zip(rows, times) if t == "11:30"), None)
    auction_times = {times[i] for i in auction}
    if "13:00" in auction_times and close_1130 is not None:
        c_1300 = next(rows[i]["close"] for i in auction if times[i] == "13:00")
        ok = abs(c_1300 * p - close_1130) <= max(C_1300_TOL * close_1130, 0.02)
        rec["c_guard"] = {"time": "13:00", "ok": ok, "ref": close_1130}
        if not ok:
            return FAIL, "c_guard_failed", f"13:00×P={c_1300 * p:.2f} 偏离 11:30 {close_1130} 超过 1%"
    elif "09:30" in auction_times:
        c_0930 = next(rows[i]["close"] for i in auction if times[i] == "09:30")
        ref = rec["_daily"]["open"]
        ok = abs(c_0930 * p - ref) <= max(C_0930_TOL * ref, 0.05)
        rec["c_guard"] = {"time": "09:30", "ok": ok, "ref": ref}
        if not ok:
            return FAIL, "c_guard_failed", f"09:30×P={c_0930 * p:.2f} 偏离日K open {ref} 超过 4%"
    return MATCH, None, None


def analyze_symbol_day(
    symbol: str, day: str, rows: list[dict], daily: dict | None,
    enriched: dict | None, p: float | None, n_hits: int, has_enriched_table: bool,
) -> dict:
    """单个 symbol·日定性。返回记录，class 为 A/B/C 或 residual。"""
    rec: dict = {
        "symbol": symbol, "date": day, "n_rows": len(rows), "n_candidate_hits": n_hits,
        "class": "residual", "reason": None, "detail": None,
    }
    if not rows:
        rec.update(reason="invalid_daily", detail="分钟分区内无该标的数据")
        return rec
    if daily is None:
        rec.update(reason="invalid_daily", detail="kline_daily 缺该标的")
        return rec
    ohlc = [daily.get(k) for k in ("open", "high", "low", "close")]
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in ohlc):
        rec.update(reason="invalid_daily", detail="日K OHLC 非正或非有限")
        return rec
    if p is None or not math.isfinite(p) or p <= 0:
        rec.update(reason="invalid_factor", detail="P_after 缺失/非有限/<=0")
        return rec
    rec["p_after"] = p
    if abs(p - 1.0) < FACTOR_MIN:
        rec.update(reason="factor_too_small", detail=f"|P-1|={abs(p - 1.0):.4f} < {FACTOR_MIN}")
        return rec
    # ETF 无 enriched 表（本次不修 ETF），跳过交叉校验；股票必须有且必须吻合
    if has_enriched_table:
        if enriched is None or not enriched.get("close"):
            rec.update(reason="factor_cross_check_failed", detail="kline_daily_enriched 缺该标的")
            return rec
        p_implied = daily["close"] / enriched["close"]
        rec["p_implied"] = p_implied
        if abs(p / p_implied - 1.0) > ENRICHED_TOL:
            rec.update(
                reason="factor_cross_check_failed",
                detail=f"P={p:.6f} 与 daily.close/enriched.close={p_implied:.6f} 偏差 > {ENRICHED_TOL}",
            )
            return rec

    eps = max(ENVELOPE_REL * daily["close"], ENVELOPE_ABS)
    hard_hit = any(
        r["close"] < daily["low"] * (1 - HARD_HIT) or r["close"] > daily["high"] * (1 + HARD_HIT)
        for r in rows
    )
    if not hard_hit:
        rec.update(reason="no_hard_hit", detail="无 5% 硬越界根")
        return rec

    labels = _labels(rows, daily, p, eps)
    times = [r["datetime"].strftime("%H:%M") for r in rows]
    n_r, n_a = labels.count("R"), labels.count("A")
    rec.update(
        eps=eps, first_time=times[0], last_time=times[-1],
        n_R=n_r, n_A=n_a, n_U=labels.count("U"), n_N=labels.count("N"),
    )
    rec["_daily"] = daily

    verdict_a, reason_a, detail_a = _check_a(rec, rows, labels, times, p)
    if verdict_a == MATCH:
        rec.update({"class": "A", "n_changed": len(rows)})
        rec.pop("_daily")
        return rec
    verdict_b, reason_b, detail_b = _check_b(rec, rows, labels, times, p)
    if verdict_b == MATCH:
        rec.update({"class": "B", "n_changed": n_a, "boundary_idx": rec["first_A"]})
        rec.pop("_daily")
        return rec
    verdict_c, reason_c, detail_c = _check_c(rec, rows, labels, times, p)
    if verdict_c == MATCH:
        rec.update({"class": "C", "n_changed": n_a, "auction_times": rec["auction_times"]})
        rec.pop("_daily")
        return rec

    # 判不准：按「哪种形态的骨架成立」选最能解释数据的原因，而不是随便取第一个失败。
    # 骨架成立的证据越强，reason 越具体；一个都不成立才落 pattern_not_recognized。
    first_a = rec.get("first_A")
    c_shape = (
        n_a > 0
        and all(times[i] in C_TIMES for i in [j for j, x in enumerate(labels) if x == "A"])
        and 1 <= n_a <= C_MAX_ROWS
    )
    b_shape = first_a is not None and first_a >= B_EDGE_ROWS and times[first_a] >= B_START_TIME
    a_shape = n_a > 0 and n_r == 0
    if c_shape:
        rec.update(reason=reason_c, detail=detail_c)
    elif b_shape:
        rec.update(reason=reason_b, detail=detail_b)
    elif a_shape:
        rec.update(reason=reason_a, detail=detail_a)
    else:
        rec.update(reason="pattern_not_recognized", detail="不满足 A/B/C 任一形态")
    rec.pop("_daily")
    return rec


def _daily_map(df: pl.DataFrame) -> dict[str, dict]:
    if df.is_empty():
        return {}
    return {r["symbol"]: r for r in df.unique(subset=["symbol"], keep="last").to_dicts()}


def run(data_dir: Path, minute_table: str, candidates: Path) -> dict:
    daily_table, enriched_table, asset_type = _table_names(minute_table)
    by_day = _load_candidates(candidates)
    pairs = [(symbol, date.fromisoformat(day)) for day, syms in by_day.items() for symbol in syms]
    p_map = _compute_p_after(pairs, data_dir, asset_type)

    records: list[dict] = []
    for day in sorted(by_day):
        symbols = sorted(by_day[day])
        minute_cols = ["symbol", "datetime", "open", "high", "low", "close"]
        minute = _read_day(data_dir, minute_table, day, symbols, minute_cols)
        if minute.is_empty():
            for symbol in symbols:
                records.append({
                    "symbol": symbol, "date": day, "n_rows": 0,
                    "n_candidate_hits": by_day[day][symbol],
                    "class": "residual", "reason": "invalid_daily",
                    "detail": f"分钟分区 date={day} 缺失或无该标的",
                })
            continue
        minute = _dedupe_minute(minute)
        daily = _daily_map(_read_day(data_dir, daily_table, day, symbols,
                                    ["symbol", "open", "high", "low", "close"]))
        enriched = (
            _daily_map(_read_day(data_dir, enriched_table, day, symbols, ["symbol", "close"]))
            if enriched_table else {}
        )
        grouped: dict[str, list[dict]] = defaultdict(list)
        for row in minute.iter_rows(named=True):
            grouped[row["symbol"]].append(row)
        for symbol in symbols:
            records.append(analyze_symbol_day(
                symbol, day, grouped.get(symbol, []), daily.get(symbol),
                enriched.get(symbol), p_map.get((symbol, date.fromisoformat(day))),
                by_day[day][symbol], enriched_table is not None,
            ))

    records.sort(key=lambda r: (r["symbol"], r["date"]))
    changes = [r for r in records if r["class"] in ("A", "B", "C")]
    residual = [r for r in records if r["class"] == "residual"]
    counts = {
        cls: sum(1 for r in records if r["class"] == cls) for cls in ("A", "B", "C")
    }
    counts["residual"] = len(residual)
    counts["total_expected"] = len(changes)
    return {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "data_dir": str(data_dir),
            "table": minute_table,
            "baseline_commit": _baseline_commit(),
            "candidates": str(candidates),
            "counts": counts,
            "params": {
                "hard_hit": HARD_HIT, "envelope_rel": ENVELOPE_REL,
                "envelope_abs": ENVELOPE_ABS, "factor_min": FACTOR_MIN,
                "enriched_tol": ENRICHED_TOL, "a_spread_max": A_SPREAD_MAX,
                "a_anchor_tol": A_ANCHOR_TOL, "b_start_time": B_START_TIME,
                "b_max_rows": B_MAX_ROWS, "b_edge_tol": B_EDGE_TOL,
                "c_0930_tol": C_0930_TOL, "c_1300_tol": C_1300_TOL,
            },
        },
        "changes": [_change_item(r) for r in changes],
        "residual": [_residual_item(r) for r in residual],
    }


def _change_item(rec: dict) -> dict:
    """按契约输出 ChangeItem。kmean/spread 只对 A 有意义，其余为 null。"""
    is_a = rec["class"] == "A"
    return {
        "symbol": rec["symbol"],
        "date": rec["date"],
        "class": rec["class"],
        "p_after": rec["p_after"],
        "n_rows": rec["n_rows"],
        "n_changed": rec["n_changed"],
        "n_candidate_hits": rec["n_candidate_hits"],
        "kmean": rec.get("kmean") if is_a else None,
        "spread": rec.get("spread") if is_a else None,
        "n_R": rec["n_R"], "n_A": rec["n_A"], "n_U": rec["n_U"], "n_N": rec["n_N"],
        "boundary_idx": rec.get("boundary_idx"),
        "boundary_time": rec.get("boundary_time"),
        "auction_times": rec.get("auction_times", []),
    }


def _residual_item(rec: dict) -> dict:
    """按契约输出 ResidualItem。"""
    return {
        "symbol": rec["symbol"],
        "date": rec["date"],
        "reason": rec["reason"],
        "detail": rec["detail"],
        "n_rows": rec["n_rows"],
        "n_candidate_hits": rec["n_candidate_hits"],
        "n_R": rec.get("n_R"), "n_A": rec.get("n_A"),
        "n_U": rec.get("n_U"), "n_N": rec.get("n_N"),
        "first_time": rec.get("first_time"), "last_time": rec.get("last_time"),
    }


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)


def _print_summary(plan: dict) -> None:
    changes, residual = plan["changes"], plan["residual"]
    for cls in ("A", "B", "C"):
        sub = [r for r in changes if r["class"] == cls]
        print(
            f"{cls:8s} symbols={len({r['symbol'] for r in sub}):3d} "
            f"symbol_days={len(sub):4d} candidate_rows={sum(r['n_candidate_hits'] for r in sub):7d} "
            f"changed_rows={sum(r['n_changed'] for r in sub):7d}"
        )
    print(
        f"{'residual':8s} symbols={len({r['symbol'] for r in residual}):3d} "
        f"symbol_days={len(residual):4d} "
        f"candidate_rows={sum(r['n_candidate_hits'] for r in residual):7d}"
    )
    print(f"expected symbol_days = {plan['meta']['counts']['total_expected']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--data-dir", type=Path, default=REPO / "data")
    parser.add_argument("--table", default="kline_minute")
    parser.add_argument("--candidates", type=Path, default=Path("/tmp/minute_out_of_range.json"))
    parser.add_argument("--out", type=Path, default=Path("/tmp/minute_basis_v5_plan.json"))
    parser.add_argument("--expect-out", type=Path, default=Path("/tmp/expected_v5.csv"))
    parser.add_argument("--residual-out", type=Path, default=Path("/tmp/residual_v5.csv"))
    args = parser.parse_args(argv)

    if not args.data_dir.is_dir():
        print(f"[ERR] data 目录不存在: {args.data_dir}", file=sys.stderr)
        return 2
    if not args.candidates.is_file():
        print(f"[ERR] 候选文件不存在: {args.candidates}", file=sys.stderr)
        return 2

    plan = run(args.data_dir, args.table, args.candidates)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(plan, ensure_ascii=False, indent=2, default=str))

    expected = [[r["symbol"], r["date"], r["class"], r["n_candidate_hits"]]
                for r in plan["changes"]]
    residual = [[r["symbol"], r["date"], r["reason"], r["n_candidate_hits"]]
                for r in plan["residual"]]
    _write_csv(args.expect_out, ["symbol", "date", "class", "n_rows"], expected)
    _write_csv(args.residual_out, ["symbol", "date", "reason", "n_rows"], residual)

    _print_summary(plan)
    print(f"plan     -> {args.out}")
    print(f"expect   -> {args.expect_out} ({len(expected)} 行)")
    print(f"residual -> {args.residual_out} ({len(residual)} 行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
