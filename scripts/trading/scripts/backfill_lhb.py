#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_lhb.py — 一次性回填龙虎榜历史到远程 StockDB daily_lhb

数据源：akshare stock_lhb_detail_em(start_date, end_date) 逐交易日拉取
范围：默认 20240801 → 20260810（可用 --start/--end 覆盖），跳过 daily_lhb 已存在的日期
字段映射对齐 akshare_collect.py 的 collect_lhb：
  date=YYYYMMDD、code=代码、name=名称、reason=上榜原因[:80]、
  close=收盘价、chg_pct=涨跌幅、net_buy=龙虎榜净买额

写入：远程 StockDB http://10.10.10.10:8000（POST /api/sql）
- daily_lhb 主键 (date, code, reason)，INSERT OR REPLACE 幂等
- 节假日 akshare 返回空 df / 抛 NoneType 异常 → 跳过不算错误（但累计 error_days，非零 exit 1）
- 每次请求后 sleep 0.6 防限流；每 50 天打印一次进度；断点续跑

用法：
  python3 backfill_lhb.py                      # 默认 20240801-20260810
  python3 backfill_lhb.py --start 20250101 --end 20260301
"""
import argparse
import logging
import time
from datetime import date, datetime, timedelta

import requests

log = logging.getLogger(__name__)

STOCKDB_URL = "http://10.10.10.10:8000"
DEFAULT_START = "20240801"
DEFAULT_END = "20260810"
SLEEP_SEC = 0.6
PROGRESS_EVERY = 50
INSERT_BATCH = 50


def stockdb_sql(sql, params=None, max_rows=500000):
    """POST /api/sql 执行任意 SQL（CREATE/INSERT/SELECT 均支持；多语句不可带 params，params 仅限最后一条语句）"""
    payload = {"sql": sql, "max_rows": max_rows}
    if params is not None:
        payload["params"] = list(params)
    r = requests.post(f"{STOCKDB_URL}/api/sql", json=payload, timeout=120)
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(f"StockDB SQL 失败: {d}")
    return d.get("rows") or []


def existing_dates():
    """断点续跑：返回 daily_lhb 中已回填的日期集合（YYYYMMDD 字符串）"""
    rows = stockdb_sql("SELECT DISTINCT date FROM daily_lhb", max_rows=500000)
    return set(str(r[0]) for r in rows)


def is_no_data_error(e):
    """akshare 对周末/节假日返回 NoneType 异常（'NoneType' object is not subscriptable）——
    这是"无数据"信号，不算错误；只有网络/API 真错误才计数。"""
    return isinstance(e, TypeError) and "NoneType" in str(e)


def fetch_lhb(date_str):
    """拉取单日龙虎榜。空 df / NoneType 异常 = 真无数据（节假日/未上市）返回 []；网络等真错误抛给上层计数。"""
    import akshare as ak

    try:
        df = ak.stock_lhb_detail_em(start_date=date_str, end_date=date_str)
    except Exception as e:
        if is_no_data_error(e):
            return []
        raise
    if df is None or len(df) == 0:
        return []
    rows = []
    for _, r in df.iterrows():
        rows.append((
            date_str,
            str(r.get('代码', '')),
            str(r.get('名称', '')),
            str(r.get('上榜原因', ''))[:80],
            float(r.get('收盘价', 0) or 0),
            float(r.get('涨跌幅', 0) or 0),
            float(r.get('龙虎榜净买额', 0) or 0),
        ))
    return rows


def insert_rows(rows):
    """批量 INSERT OR REPLACE（每批 50 行，避免单请求过大）"""
    for i in range(0, len(rows), INSERT_BATCH):
        batch = rows[i:i + INSERT_BATCH]
        ph = ",".join("(?,?,?,?,?,?,?)" for _ in batch)
        params = [v for row in batch for v in row]
        stockdb_sql(
            "INSERT OR REPLACE INTO daily_lhb "
            "(date, code, name, reason, close, chg_pct, net_buy) VALUES " + ph,
            params=params,
            max_rows=100,
        )
        time.sleep(SLEEP_SEC)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # fail-fast：venv 缺 akshare 时立即报错，不跑全程 0 行
    try:
        import akshare  # noqa: F401
    except ImportError:
        log.error("venv 缺少 akshare，请先 uv pip install --python scripts/.venv/bin/python akshare")
        raise SystemExit(2)

    parser = argparse.ArgumentParser(description="回填龙虎榜历史到远程 daily_lhb")
    parser.add_argument("--start", default=DEFAULT_START, help="起始日期 YYYYMMDD")
    parser.add_argument("--end", default=DEFAULT_END, help="结束日期 YYYYMMDD")
    args = parser.parse_args()

    start = datetime.strptime(args.start, "%Y%m%d").date()
    end = datetime.strptime(args.end, "%Y%m%d").date()
    if start > end:
        raise ValueError(f"--start({start}) 不能晚于 --end({end})")

    done_dates = existing_dates()
    log.info("已回填日期 %d 天（跳过不重复拉取）", len(done_dates))

    day = start
    backfilled_days = 0
    total_rows = 0
    max_date = None
    scanned = 0
    error_days = 0
    while day <= end:
        date_str = day.strftime("%Y%m%d")
        scanned += 1
        if date_str not in done_dates:
            try:
                rows = fetch_lhb(date_str)
            except Exception as e:
                error_days += 1
                log.warning("%s 拉取异常(%s): %s", date_str, type(e).__name__, e)
                time.sleep(SLEEP_SEC)
                day += timedelta(days=1)
                continue
            if rows:
                insert_rows(rows)
                backfilled_days += 1
                total_rows += len(rows)
                max_date = date_str
                log.info("%s: %d 条", date_str, len(rows))
            time.sleep(SLEEP_SEC)
        day += timedelta(days=1)
        if scanned % PROGRESS_EVERY == 0:
            log.info("进度: 已扫 %d 天到 %s (回填 %d 天, %d 行, 异常 %d 天)", scanned, day, backfilled_days, total_rows, error_days)

    print(f"回填天数={backfilled_days} 总行数={total_rows} 最大日期={max_date or '无'} 异常天数={error_days}")
    if error_days:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
