#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_sector_market_hist.py — 回填 daily_sectors / daily_concepts / daily_market 历史数据 → 远程 StockDB

背景（kanban t_ec49d3e9）: 数据迁移后远程仅有 2026-08-06 一天的板块/大盘数据，导致
  - daily_board_report.detect_market_state: <5 行 → 恒 "🟡 震荡市(缺数据)"，熔断检查退化
  - analyze_sectors: 要求 ≥3 天数据 → 恒 "今日无S/A级机会"（分级失效）
  - daily_board_review_v4/v5 板块趋势: <3 天 → "板块数据不足"

数据源: 同花顺 d.10jqka.com.cn v4 line API（2026-08-06 实测可达，同花顺官网页面接口被反爬但 v4 line 可用）
  - 行业板块指数: /v4/line/bk_{code}/01/{year}.js  (经 akshare stock_board_industry_index_ths)
  - 概念板块指数: /v4/line/bk_{code}/01/{year}.js  (经 akshare stock_board_concept_index_ths)
  - 大盘指数:     /v4/line/hs_{code}/01/{year}.js   (直接请求, 含 close/volume/amount/涨跌幅)
  返回字段: 日期,开盘,最高,最低,收盘,成交量,成交额(元),涨跌幅,...

写入: 远程 StockDB POST /api/sql INSERT OR REPLACE（幂等可重跑）
  表: daily_sectors(date+sector_code PK), daily_concepts(date+concept_code PK), daily_market(date+index_code PK)
  amount 单位: 亿（与 collect_remote_aux 一致）; daily_market.volume 单位: 股, amount 单位: 元

用法:
  python3 backfill_sector_market_hist.py                    # 全量回填 2024-01-01 ~ 2026-08-31
  python3 backfill_sector_market_hist.py --only market      # 只回填大盘
  python3 backfill_sector_market_hist.py --start 20250101   # 自定义起点
  python3 backfill_sector_market_hist.py --limit 3          # 冒烟测试(只处理前N个板块)
"""
import argparse
import json
import sys
import time
from datetime import datetime

import requests

STOCKDB_URL = "http://10.10.10.10:8000"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
THS_HEADERS = {
    "User-Agent": UA,
    "Referer": "http://q.10jqka.com.cn/",
}

# 大盘指数: 远程 index_code -> 同花顺 v4 line 代码
INDEX_MAP = [
    ("sh000001", "hs_1A0001"),
    ("sz399001", "hs_399001"),
    ("sz399006", "hs_399006"),
]


def remote_sql(sql, params=None, max_rows=500000):
    r = requests.post(STOCKDB_URL + "/api/sql",
                      json={"sql": sql, "params": params or [], "max_rows": max_rows},
                      timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"remote_sql {r.status_code}: {r.text[:300]}")
    return r.json()


def remote_insert(table, rows, batch=400):
    """分批 INSERT OR REPLACE 到远程表, 幂等"""
    if not rows:
        print(f"  {table}: 无数据, 跳过")
        return 0
    cols = list(rows[0].keys())
    col_sql = ", ".join(cols)
    n = 0
    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        vals_sql, params = [], []
        for row in chunk:
            ph = []
            for c in cols:
                params.append(row.get(c))
                ph.append("?")
            vals_sql.append(f"({', '.join(ph)})")
        sql = (f"INSERT OR REPLACE INTO {table} ({col_sql}) VALUES "
               f"{', '.join(vals_sql)}")
        r = requests.post(STOCKDB_URL + "/api/sql",
                          json={"sql": sql, "params": params}, timeout=180)
        if r.status_code != 200:
            raise RuntimeError(f"{table} insert {r.status_code}: {r.text[:300]}")
        n += len(chunk)
        if (i // batch + 1) % 50 == 0:
            print(f"    ...已写入 {n}/{len(rows)}")
    print(f"  {table}: 写入 {n} 行")
    return n


def _to_dash(d8):
    """20260105 -> 2026-01-05"""
    return f"{d8[:4]}-{d8[4:6]}-{d8[6:8]}"


def fetch_v4_lines(ths_code, start_year, end_year):
    """直接请求同花顺 v4 line API, 返回 [(date8, open, high, low, close, volume, amount, pct)]"""
    rows = []
    for year in range(start_year, end_year + 1):
        url = f"https://d.10jqka.com.cn/v4/line/{ths_code}/01/{year}.js"
        try:
            r = requests.get(url, headers=THS_HEADERS, timeout=20)
            r.raise_for_status()
        except Exception as e:
            print(f"    {ths_code} {year} 请求失败: {e}")
            continue
        txt = r.text
        i = txt.find("{")
        if i < 0:
            continue
        try:
            data = json.loads(txt[i:txt.rfind("}") + 1]).get("data", "")
        except Exception:
            continue
        for seg in data.split(";"):
            f = seg.split(",")
            if len(f) < 8 or not f[0]:
                continue
            try:
                rows.append((f[0], float(f[1]), float(f[2]), float(f[3]),
                             float(f[4]), float(f[5]), float(f[6]), float(f[7])))
            except ValueError:
                continue
        time.sleep(0.1)
    return rows


def backfill_market(start_date, end_date):
    print("[1/3] 大盘指数 → daily_market ...")
    start_year = int(start_date[:4])
    end_year = int(end_date[:4])
    today = datetime.now().strftime("%Y%m%d")
    total = 0
    for idx_code, ths_code in INDEX_MAP:
        rows = fetch_v4_lines(ths_code, start_year, end_year)
        # 跨年前收: 取 start_year-1 年最后收盘, 让区间首日也有真实涨跌幅
        prev_year = fetch_v4_lines(ths_code, start_year - 1, start_year - 1)
        out = []
        prev_close = prev_year[-1][4] if prev_year else None
        for (d8, _o, _h, _l, close, volume, amount, _pct) in rows:
            # 今日行跳过: v4 文件当日可能是盘中快照（保留 collect_remote_aux 的 qt 收盘行）
            if d8 == today:
                continue
            # 先维护 prev_close 链（区间外的天也更新，保证单日回填的 pct 是"对前一日"的真实涨跌幅）
            if prev_close is None or prev_close == 0:
                prev_close = close
                continue
            pct = (close / prev_close - 1) * 100
            prev_close = close
            if not (start_date <= d8 <= end_date):
                continue
            out.append({
                "date": _to_dash(d8),
                "index_code": idx_code,
                "close": round(close, 4),
                "change_pct": round(pct, 2),
                "volume": int(volume),
                "amount": round(amount, 2),
                "source": "10jqka_v4",
            })
        print(f"  {idx_code} ({ths_code}): {len(out)} 天")
        total += remote_insert("daily_market", out)
    return total


def _df_rows_to_sectors(df, code, name):
    """akshare 行业/概念指数 DataFrame -> daily_sectors 行"""
    out = []
    prev_close = None
    today = datetime.now().strftime("%Y-%m-%d")
    for _, r in df.iterrows():
        d = str(r["日期"])
        if d == today:
            continue  # v4 当日行可能是盘中快照, 保留 collect_remote_aux 的当日行
        close = float(r["收盘价"])
        amount = float(r["成交额"])
        if prev_close is None or prev_close == 0:
            prev_close = close
            continue  # 无前收, 跳过首行
        pct = (close / prev_close - 1) * 100
        out.append({
            "date": d,
            "sector_code": str(code),
            "sector_name": name,
            "change_pct": round(pct, 2),
            "amount": round(amount / 1e8, 2),
            "source": "10jqka_v4",
        })
        prev_close = close
    return out


def backfill_sectors(start_date, end_date, limit=None):
    print("[2/3] 行业板块 → daily_sectors ...")
    try:
        import akshare as ak
    except ImportError:
        print("  akshare 不可用, 跳过行业板块回填")
        return 0
    names = ak.stock_board_industry_name_ths()
    print(f"  行业板块数: {len(names)}")
    if limit:
        names = names.head(limit)
    total = 0
    for i, row in names.iterrows():
        name, code = row["name"], str(row["code"])
        try:
            df = ak.stock_board_industry_index_ths(
                symbol=name, start_date=str(int(start_date) - 1), end_date=end_date)
            if df is None or len(df) == 0:
                print(f"  [{i}] {name}({code}): 无数据, 跳过")
                continue
            out = _df_rows_to_sectors(df, code, name)
            n = remote_insert("daily_sectors", out)
            total += n
            print(f"  [{i}] {name}({code}): {len(out)} 天 → {n} 行")
        except Exception as e:
            print(f"  [{i}] {name}({code}): 失败 {str(e)[:120]}")
        time.sleep(0.15)
    return total


def _df_rows_to_concepts(df, code, name):
    out = []
    prev_close = None
    today = datetime.now().strftime("%Y-%m-%d")
    for _, r in df.iterrows():
        d = str(r["日期"])
        if d == today:
            continue  # v4 当日行可能是盘中快照, 保留 collect_remote_aux 的当日行
        close = float(r["收盘价"])
        amount = float(r["成交额"])
        if prev_close is None or prev_close == 0:
            prev_close = close
            continue
        pct = (close / prev_close - 1) * 100
        out.append({
            "date": d,
            "concept_code": str(code),
            "concept_name": name,
            "change_pct": round(pct, 2),
            "amount": round(amount / 1e8, 2),
            "source": "10jqka_v4",
        })
        prev_close = close
    return out


def backfill_concepts(start_date, end_date, limit=None):
    print("[3/3] 概念板块 → daily_concepts ...")
    try:
        import akshare as ak
    except ImportError:
        print("  akshare 不可用, 跳过概念板块回填")
        return 0
    names = ak.stock_board_concept_name_ths()
    print(f"  概念板块数: {len(names)}")
    if limit:
        names = names.head(limit)
    total = 0
    for i, row in names.iterrows():
        name, code = row["name"], str(row["code"])
        try:
            df = ak.stock_board_concept_index_ths(
                symbol=name, start_date=str(int(start_date) - 1), end_date=end_date)
            if df is None or len(df) == 0:
                print(f"  [{i}] {name}({code}): 无数据, 跳过")
                continue
            out = _df_rows_to_concepts(df, code, name)
            n = remote_insert("daily_concepts", out)
            total += n
            print(f"  [{i}] {name}({code}): {len(out)} 天 → {n} 行")
        except Exception as e:
            print(f"  [{i}] {name}({code}): 失败 {str(e)[:120]}")
        time.sleep(0.12)
    return total


def main():
    ap = argparse.ArgumentParser(description="回填板块/大盘历史数据到远程 StockDB")
    ap.add_argument("--start", default="20240101", help="起始日期 YYYYMMDD")
    ap.add_argument("--end", default="20260831", help="结束日期 YYYYMMDD")
    ap.add_argument("--only", choices=["sectors", "concepts", "market"], default=None)
    ap.add_argument("--limit", type=int, default=None, help="冒烟测试: 只处理前N个板块")
    args = ap.parse_args()

    print(f"===== 历史回填 {args.start} ~ {args.end} =====")
    t0 = time.time()
    if args.only in (None, "market"):
        backfill_market(args.start, args.end)
    if args.only in (None, "sectors"):
        backfill_sectors(args.start, args.end, args.limit)
    if args.only in (None, "concepts"):
        backfill_concepts(args.start, args.end, args.limit)
    print(f"\n✅ 回填完成, 耗时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
