#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eltdx 涨停明细的**覆盖度审计** —— 只读，不写任何数据。

## 为什么要有这个脚本

`ext_limit_board` 存的是通达信 `f10.limit_up_down_list()` 的明细行。2026-11-02
逐日核对发现明细**不等于**全市场涨停名单：

- 2026-10-30 三种口径给出三个数：明细 47 / 汇总 summary 76 / 日K 实测 60。
- 漏掉的 13 只集中在 `sz30x`（6）/ `sh68x`（4）/ `bj92x`（2）/ `sh60x`（1）。
- 但覆盖不是「只差非主板」这么简单：10-28 明细里有 23 只 `sz30`、8 只 `sh68`，
  10-29 只有 3 只 `sz30`、0 只 `sh68`。**按规则不该这样波动**，所以需要量化。

本脚本用日K 独立推算「当日真实涨停名单」，再与明细逐日比对，产出：
每个板块的覆盖率、假阳性、漏判明细、状态口径差异（明细说 broken 但收盘涨停）。

## 涨停价规则（按板块，2020 年注册制改革后）

| 代码段 | 板块 | 涨停幅度 |
| :--- | :--- | ---: |
| `sz30` | 创业板（2020-08-24 起） | 20% |
| `sh68` | 科创板 | 20% |
| `bj` | 北交所 | 30% |
| 其余 | 主板 | 10% |

**用「收盘价 == 最高价」判定涨停**,不纯看涨幅 —— 涨停封死的票收盘价必等于当日最高价，
这比「涨幅 > N%」稳健（避免复权误差、一字板误判）。涨幅阈值只作二次确认。

ST 股涨停 5%，本脚本按主板 10% 规则会漏判，报告里单列。

## 用法

    scripts/trading/.venv/bin/python scripts/ops/audit_eltdx_coverage.py --days 60
    scripts/trading/.venv/bin/python scripts/ops/audit_eltdx_coverage.py \
        --start 2026-08-01 --end 2026-10-31 --out data/eltdx_coverage_audit.json

输出：stdout 打印人读报告，`--out` 另存 JSON 供后续比对。
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"

# 各板块涨停幅度（%）。北交所 30%，创业板 2020-08-24 起改 20%（此前 10%）。
_LIMIT_PCT = {"sz30": 20.0, "sh68": 20.0, "bj": 30.0}
_DEFAULT_LIMIT_PCT = 10.0

# 创业板注册制改革的生效日：之前 sz30 还是 10% 涨停
_CHINEXT_REFORM = date(2020, 8, 24)


def board_of(full_code: str) -> str:
    """`sz300149` → `sz30`；`sh688066` → `sh68`；`bj920156` → `bj`；`sh600745` → `sh60`。"""
    p = full_code[:4]
    if p.startswith("bj"):
        return "bj"
    if p in ("sz30", "sh68", "sh60", "sz00", "sh90", "sz20"):
        return p
    return p


def limit_pct_for(full_code: str, day: date) -> float:
    board = board_of(full_code)
    if board == "sz30" and day < _CHINEXT_REFORM:
        return _DEFAULT_LIMIT_PCT
    return _LIMIT_PCT.get(board, _DEFAULT_LIMIT_PCT)


def is_limit_up(bar, prev_close: float | None, full_code: str, day: date) -> bool:
    """判定该 bar 是否为涨停收盘。

    两条同时成立才算：**收盘 == 最高**（封死）且涨幅达到板块涨停幅度。
    用 eps 容忍毫元级舍入。
    """
    if prev_close is None or prev_close <= 0:
        return False
    close, high = float(bar.close), float(bar.high)
    # 一字板 / 封死：收盘就是最高价
    if abs(close - high) > 1e-6:
        return False
    pct = (close / prev_close - 1.0) * 100.0
    target = limit_pct_for(full_code, day)
    # 容差 0.3 个百分点：涨停价按分取整，实测 +9.98%/+19.97% 都算封板
    return pct >= target - 0.3


def is_st(bar) -> bool:
    return False  # KlineBar 无名称字段，ST 无法从日K判断；由调用方按名称注入


def main() -> int:
    ap = argparse.ArgumentParser(description="eltdx 涨停明细覆盖度审计（只读）")
    ap.add_argument("--days", type=int, default=60, help="审计最近 N 个自然日（默认 60）")
    ap.add_argument("--start", help="起始日 YYYY-MM-DD，给定时覆盖 --days")
    ap.add_argument("--end", help="结束日 YYYY-MM-DD，默认今天")
    ap.add_argument("--out", help="把结果 JSON 写到这个路径")
    ap.add_argument("--batch", type=int, default=80, help="日K 批大小（eltaex 上限 80）")
    ap.add_argument("--quiet", action="store_true", help="只打印汇总")
    args = ap.parse_args()

    import eltdx

    end = date.fromisoformat(args.end) if args.end else date.today()
    start = (
        date.fromisoformat(args.start)
        if args.start
        else end - timedelta(days=args.days)
    )

    client = eltdx.TdxClient()
    try:
        # 1. 交易日历（eltdx 自带 workdays，不含未来日期）
        days = sorted(client.workdays.range(start, end))
        if not days:
            print(f"⚠️  {start} ~ {end} 没有交易日", file=sys.stderr)
            return 1
        print(f"审计区间 {days[0]} ~ {days[-1]}，共 {len(days)} 个交易日")

        # 2. 全市场代码（只取 A 股）
        codes = list(client.codes.all_a_shares())
        print(f"全市场标的 {len(codes)} 只")

        # 3. 逐日拉明细（真源对照项）
        detail_by_day: dict[str, dict[str, str]] = {}
        for d in days:
            key = d.strftime("%Y%m%d")
            try:
                lad = client.f10.limit_up_down_list(d.isoformat(), d.isoformat())
                rows = lad.rows or []
            except Exception as exc:  # noqa: BLE001
                print(f"  {d} 明细拉取失败: {exc}", file=sys.stderr)
                rows = []
            detail_by_day[key] = {r.full_code: r.status for r in rows}
        print(f"明细拉取完成")

        # 4. 逐日从日K 推算真实涨停（需要前一日收盘，故多拉 1 根）
        #    一次拉全市场 count=300 的日K，再按日期切片，避免逐日重复请求
        print("拉全市场日K（约 1~2 分钟）…")
        bars_by_code: dict[str, list] = {}
        for i in range(0, len(codes), args.batch):
            batch = codes[i : i + args.batch]
            try:
                res = client.bars.get(batch, period="day", count=300)
            except Exception as exc:  # noqa: BLE001
                print(f"  日K批失败 {i}: {exc}", file=sys.stderr)
                continue
            for k, series in res.items():
                bs = series.bars if hasattr(series, "bars") else list(series)
                bars_by_code[k] = bs
        print(f"日K拉取完成，{len(bars_by_code)} 只")

        # 5. 建索引：每个 code 的 time -> 下标
        idx_map: dict[str, dict[str, int]] = {}
        for code, bs in bars_by_code.items():
            m = {}
            for j, b in enumerate(bs):
                m[str(b.time)[:10]] = j
            idx_map[code] = m

        # 6. 逐日比对
        per_day = []
        board_tot = defaultdict(lambda: {"real": 0, "hit": 0, "fp": 0, "broken_but_up": 0})
        total = {"real": 0, "hit": 0, "fp": 0, "miss": 0, "broken_but_up": 0}
        missed_samples: list[dict] = []
        fp_samples: list[dict] = []

        for d in days:
            key = d.strftime("%Y%m%d")
            iso = d.isoformat()
            detail = detail_by_day.get(key, {})
            real: set[str] = set()

            for code, bs in bars_by_code.items():
                j = idx_map[code].get(iso)
                if j is None or j == 0:
                    continue
                prev_close = float(bs[j - 1].close)
                if is_limit_up(bs[j], prev_close, code, d):
                    real.add(code)

            detail_up = {c for c, s in detail.items() if s == "limit_up"}
            detail_broken = {c for c, s in detail.items() if s == "broken"}

            hit = real & detail_up
            miss = real - detail_up
            fp = detail_up - real
            # 明细说炸板、但日K 收盘封死 → 状态口径差异
            broken_but_up = real & detail_broken

            row = {
                "date": iso,
                "real": len(real),
                "detail_up": len(detail_up),
                "hit": len(hit),
                "miss": len(miss),
                "fp": len(fp),
                "broken_but_up": len(broken_but_up),
                "coverage": round(len(hit) / len(real), 4) if real else None,
            }
            per_day.append(row)

            for b in board_tot:
                pass
            for b in set(list(board_of(c) for c in real) + [board_of(c) for c in miss] + [board_of(c) for c in fp]):
                board_tot[b]
            for c in real:
                board_tot[board_of(c)]["real"] += 1
            for c in hit:
                board_tot[board_of(c)]["hit"] += 1
            for c in fp:
                board_tot[board_of(c)]["fp"] += 1
            for c in broken_but_up:
                board_tot[board_of(c)]["broken_but_up"] += 1

            total["real"] += len(real)
            total["hit"] += len(hit)
            total["miss"] += len(miss)
            total["fp"] += len(fp)
            total["broken_but_up"] += len(broken_but_up)

            if not args.quiet and (miss or fp or broken_but_up):
                print(
                    f"  {iso}: 真涨停 {len(real):3d} 明细涨停 {len(detail_up):3d} "
                    f"命中 {len(hit):3d} 漏 {len(miss):3d} 假 {len(fp):3d} "
                    f"炸板但涨停 {len(broken_but_up):2d}"
                )
            for c in sorted(miss)[:3]:
                missed_samples.append({"date": iso, "code": c, "board": board_of(c)})
            for c in sorted(fp)[:3]:
                fp_samples.append({"date": iso, "code": c, "board": board_of(c)})

        # 7. 汇总报告
        print("\n" + "=" * 78)
        print("覆盖度审计汇总")
        print("=" * 78)
        print(f"区间        : {days[0]} ~ {days[-1]}（{len(days)} 个交易日）")
        print(f"真实涨停合计: {total['real']:,}")
        if total["real"]:
            print(
                f"明细命中    : {total['hit']:,} "
                f"（覆盖率 {total['hit'] / total['real'] * 100:.1f}%）"
            )
        print(f"明细漏判    : {total['miss']:,}（{total['miss'] / max(total['real'], 1) * 100:.1f}%）")
        print(f"明细假阳性  : {total['fp']:,}")
        print(f"状态口径差异: {total['broken_but_up']:,}（明细说炸板但日K 收盘封死）")

        print("\n按板块拆分：")
        hdr = f"{'板块':<8}{'真实':>8}{'命中':>8}{'覆盖率':>10}{'假阳性':>8}{'炸板但涨停':>12}"
        print(hdr)
        print("-" * len(hdr))
        for b in sorted(board_tot, key=lambda x: -board_tot[x]["real"]):
            v = board_tot[b]
            cov = f"{v['hit'] / v['real'] * 100:.1f}%" if v["real"] else "-"
            print(
                f"{b:<8}{v['real']:>8}{v['hit']:>8}{cov:>10}"
                f"{v['fp']:>8}{v['broken_but_up']:>12}"
            )

        # 8. 逐日稳定性：覆盖率是否波动
        covs = [r["coverage"] for r in per_day if r["coverage"] is not None]
        if covs:
            print(
                f"\n日覆盖率 中位数 {sorted(covs)[len(covs) // 2] * 100:.1f}%  "
                f"最低 {min(covs) * 100:.1f}%  最高 {max(covs) * 100:.1f}%"
            )
            worst = sorted(per_day, key=lambda r: r["coverage"] or 0)[:5]
            print("最差 5 天：")
            for r in worst:
                print(
                    f"  {r['date']} 覆盖率 {r['coverage'] * 100:.1f}% "
                    f"（真 {r['real']} / 命中 {r['hit']} / 漏 {r['miss']}）"
                )

        result = {
            "range": {"start": days[0].isoformat(), "end": days[-1].isoformat()},
            "trading_days": len(days),
            "total": total,
            "by_board": {k: dict(v) for k, v in board_tot.items()},
            "per_day": per_day,
            "missed_samples": missed_samples[:200],
            "fp_samples": fp_samples[:200],
        }
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"\n结果已写入 {out_path}")
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
