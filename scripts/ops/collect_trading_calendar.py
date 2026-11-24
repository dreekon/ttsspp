#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集 A 股交易日历并写入 data/trading_calendar/all.parquet。

## 为什么单独一个脚本

采集与消费分离：脚本写表，backend 只读表（`app/services/trading_calendar.py`）。
采集端可以依赖外部服务，backend 运行时不行。

## 主源：AxData `trade_cal`

本机常驻的 AxData（`127.0.0.1:8666`）自带全量交易日历表，一次 `/v1/query`
拿回全部行（实测 13162 行，`1990-12-19 ~ 2026-12-31`，含休市日与
`pretrade_date` / `next_trade_date` 字段）。

**2026-11-24 从 eltdx 切到 AxData**，理由：
- 覆盖更全：eltdx 只到 `2006-01-04`，AxData 到 `1990-12-19`，与本地
  `kline_daily` 分区起点对齐（旧口径下 3752 个交易日「源端有、日历没有」）。
- 去许可依赖：eltdx 是 Non-Commercial Research 许可的第三方库，带 Mach-O
  x86_64 原生库且 import 即连通达信服务器；AxData 是纯 HTTP 的本地服务。
- 单次全量：不再需要「增量 45 天」的滚动窗口，也不怕漏跑某天。

## 用法

    # 从 AxData 全量同步（日常，幂等）
    python scripts/ops/collect_trading_calendar.py

    # 抓未来日期（深交所官方月历，AxData 未覆盖次年时用）
    python scripts/ops/collect_trading_calendar.py --year 2026

    # 只看不写
    ... --dry-run

## 备用源：深交所（szse.cn 月历 API）

AxData 的 `trade_cal` 覆盖到**当年年末**；次年休市安排要等国务院公布后
数据侧才会补进来。在那之前用深交所 `onepersistenthour` 月历接口（按月返回
`jybz` 交易标志）抓满全年，实测 2026 全年 242 个交易日、可到 12-31。

两套结果**交叉校验**（`--year` 会拿已到期的部分比对本地表），发现分歧就告警，
不会静默覆盖。

## 兜底设计

即使跨年忘了跑 `--year`，也不会停摆：`app/services/trading_day.py` 的探测链
是「本地日历表 → fuyao 日历 → tickflow 行情戳」，日历覆盖不到时自动落到后两环
（只是从「知道」降级成「猜」）。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

import polars as pl

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
sys.path.insert(0, str(ROOT / "backend"))

from app.services import trading_calendar as tc  # noqa: E402

# AxData `trade_cal` 实测最早 1990-12-19（上交所开市日）
EARLIEST = date(1990, 12, 19)

# 与 app/plugins/axdata/client.py 同一默认地址；这里用 urllib 直连而非 import
# 该客户端，避免给本脚本的 venv 增加 httpx 依赖（scripts/trading/.venv 没有）。
AXDATA_URL = "http://127.0.0.1:8666/v1/query"
AXDATA_TIMEOUT_S = 30.0


def fetch_axdata_trade_cal() -> list[date]:
    """从 AxData `trade_cal` 拉全量交易日（is_open=1）。

    失败返回空列表（由调用方决定是否容忍）。`limit=None` 发的是显式
    `"limit": null`（不设上限），不能省略该字段 —— AxData 源端默认值 1000
    会静默截断（见 client.query 的注记）。
    """
    body = {
        "table": "trade_cal",
        "fields": ["cal_date", "is_open", "exchange", "source"],
        "limit": None,
    }
    req = urllib.request.Request(
        AXDATA_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=AXDATA_TIMEOUT_S) as resp:  # noqa: S310 — 固定回环地址
            payload = json.load(resp)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"[axdata] trade_cal 拉取失败: {exc}", file=sys.stderr)
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        print("[axdata] 响应结构异常: data 不是数组", file=sys.stderr)
        return []
    days: list[date] = []
    for row in rows:
        if int(row.get("is_open") or 0) != 1:
            continue
        raw = str(row.get("cal_date") or "")
        try:
            days.append(datetime.strptime(raw, "%Y%m%d").date())
        except ValueError:
            continue
    return sorted(set(days))



SZSE_MONTH_API = (
    "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList?month={y}-{m:02d}"
)


def fetch_year_szse(year: int) -> list[date]:
    """从深交所月历接口拉 `year` 全年的交易日（含未来日期）。

    返回空列表表示该年还没公布（如 2027 年初）—— 调用方据此提示「等国务院
    公布休市安排」。逐月请求共 12 次，全量约 2~3 秒。
    """
    import json
    import urllib.error
    import urllib.request

    days: list[date] = []
    for month in range(1, 13):
        url = SZSE_MONTH_API.format(y=year, m=month)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 — 固定 https 域名
                payload = json.load(resp)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            print(f"[szse] {year}-{month:02d} 拉取失败: {exc}", file=sys.stderr)
            continue
        for row in payload.get("data") or []:
            # jybz: "1"=交易日, "0"=休市
            if str(row.get("jybz")) != "1":
                continue
            try:
                days.append(datetime.strptime(str(row["jyrq"]), "%Y-%m-%d").date())
            except (KeyError, ValueError):
                continue
    return sorted(days)


def verify_against_partitions(days: list[date]) -> list[str]:
    """用本地 kline_daily 分区名交叉校验。

    分区名就是真实交易过的日子，是**独立于日历源的第二个证据源**。
    两边的差异直接打印出来 —— 这正是过去「跳周末」实现做不到的自检。
    """
    part_dir = DATA_DIR / "kline_daily"
    if not part_dir.exists():
        return []
    local: set[date] = set()
    for p in part_dir.glob("date=*"):
        try:
            local.add(datetime.strptime(p.name.split("=", 1)[1], "%Y-%m-%d").date())
        except ValueError:
            continue
    if not local:
        return []
    got = set(days)
    span_lo, span_hi = min(got), max(got)
    # 只比对「分区定型」的部分：当日分区要等盘后 19:00 管道才写，拿它比会天天报假差异；
    # 未来日期同理（日历有、分区当然没有）。
    cutoff = min(span_hi, date.today() - timedelta(days=1))
    only_remote = sorted(d for d in got - local if d <= cutoff)
    only_local = sorted(d for d in local - got if span_lo <= d <= span_hi)
    msgs = []
    if only_remote:
        msgs.append(
            f"仅日历有 {len(only_remote)} 天: {[str(d) for d in only_remote[:10]]}"
        )
    if only_local:
        msgs.append(
            f"仅本地分区有 {len(only_local)} 天: {[str(d) for d in only_local[:10]]}"
        )
    return msgs


def _cross_check(remote: list[date], *, source: str, span_hi: date) -> list[str]:
    """把远程日历与本地表在**重叠区间**逐日比对，返回差异说明。

    重叠区间 = [remote 最早, min(remote 最新, span_hi)]。只比重叠段：
    深交所含未来日期、本地表只到最近一次采集日，全量比会报一堆假差异。
    """
    df = tc.load(DATA_DIR, force=True)
    if df is None or df.is_empty():
        return [f"[verify/{source}] 本地表不存在, 跳过交叉校验"]
    local = set(df.filter(pl.col("is_open"))["date"].to_list())
    if not local:
        return [f"[verify/{source}] 本地表无交易日, 跳过交叉校验"]
    lo, hi = min(remote), min(max(remote), span_hi)
    remote_in = {d for d in remote if lo <= d <= hi}
    local_in = {d for d in local if lo <= d <= hi}
    msgs = []
    only_remote = sorted(remote_in - local_in)
    only_local = sorted(local_in - remote_in)
    if only_remote:
        msgs.append(f"[verify/{source}] 仅远程有 {len(only_remote)} 天: {[str(d) for d in only_remote[:10]]}")
    if only_local:
        msgs.append(f"[verify/{source}] 仅本地有 {len(only_local)} 天: {[str(d) for d in only_local[:10]]}")
    return msgs


def main() -> int:
    ap = argparse.ArgumentParser(description="采集 A 股交易日历")
    ap.add_argument(
        "--year",
        type=int,
        default=None,
        help="按年抓满（深交所，含未来日期）。--year 2026 / --year 0(当年+次年)",
    )
    ap.add_argument("--dry-run", action="store_true", help="只拉不写")
    args = ap.parse_args()

    today = date.today()

    # ---- 年度模式：深交所（含未来日期，一次抓满） ----
    if args.year is not None:
        years = [today.year, today.year + 1] if args.year == 0 else [args.year]
        all_days: list[date] = []
        for y in years:
            print(f"[szse] 抓取 {y} 全年 ...")
            got = fetch_year_szse(y)
            if not got:
                print(
                    f"[szse] {y} 年无数据 —— 次年休市安排通常由国务院在 11-12 月公布, "
                    f"未公布前深交所也返回空。已跳过。",
                    file=sys.stderr,
                )
                continue
            print(f"[szse] {y} 年 {len(got)} 个交易日, 首={got[0]} 尾={got[-1]}")
            for m in _cross_check(got, source="szse", span_hi=today):
                print(m)
            all_days.extend(got)
        if not all_days:
            print("[error] 深交所未返回任何交易日, 未写入", file=sys.stderr)
            return 2
        if args.dry_run:
            print(f"[dry-run] 不写盘 (共 {len(all_days)} 天)")
            return 0
        added = tc.upsert(DATA_DIR, all_days, source="szse")
        df = tc.load(DATA_DIR, force=True)
        total = df.height if df is not None else 0
        span = f"{df['date'].min()} ~ {df['date'].max()}" if df is not None else "-"
        print(f"[write] 新增 {added} 行, 表内共 {total} 行 ({span})")
        return 0

    # ---- 主路径：AxData trade_cal 全量同步（幂等） ----
    print("[axdata] fetch trade_cal ...")
    days = fetch_axdata_trade_cal()
    if not days:
        print(
            "[error] AxData trade_cal 返回空，未写入任何数据"
            "（检查 127.0.0.1:8666 是否在线）",
            file=sys.stderr,
        )
        return 2
    print(f"[axdata] 得到 {len(days)} 个交易日, 首={days[0]} 尾={days[-1]}")

    problems = verify_against_partitions(days)
    if problems:
        for m in problems:
            print(f"[verify] {m}")
    else:
        print("[verify] 与本地 kline_daily 分区完全一致（已定型区间）")

    if args.dry_run:
        print("[dry-run] 不写盘")
        return 0

    added = tc.upsert(DATA_DIR, days, source="axdata")
    df = tc.load(DATA_DIR, force=True)
    total = df.height if df is not None else 0
    span = f"{df['date'].min()} ~ {df['date'].max()}" if df is not None else "-"
    print(f"[write] 新增 {added} 行, 表内共 {total} 行 ({span})")

    # 自检：国庆法定假日（10-01/10-02，任何年份都休市）不该有交易日记录。
    # 不能用「10-01~10-07」这种区间：长假安排逐年不同 —— 1999 年前无黄金周
    # （1991-10-03 照常交易）、2008 年 10-06 已开市，都会误报。真实差异已由
    # 上面的 verify_against_partitions 对 kline_daily 分区交叉校验兜住。
    bad = [d for d in days if d.month == 10 and d.day in (1, 2)]
    if bad:
        print(f"[warn] 国庆法定假日出现交易日记录: {[str(d) for d in bad[:5]]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
