#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""thsdk 数据 → 远程 StockDB 入库。

内容:
  1. ths_auction_anomaly  沪深集合竞价异动(全量, 当日)
  2. ths_big_order_flow   大单流逐笔(自选股A股, --max-stocks 控制防风控)
  3. ths_watchlist        自选股分组(本地缓存解析, 不依赖网络)

用法:
    python3 ths_to_stockdb.py                 # 全部
    python3 ths_to_stockdb.py --only watchlist   # 只入自选
    python3 ths_to_stockdb.py --max-stocks 30    # 大单流最多30只

注意: 竞价异动/大单流走 thsdk 游客通道, 失效时对应部分跳过并报错;
      自选股走本地缓存, 稳定。表自动创建(幂等 INSERT OR REPLACE)。
"""
import sys, os, argparse, json, time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")
import requests

STOCKDB_URL = "http://10.10.10.10:8000"
TZ = timezone(timedelta(hours=8))


def _now():
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")

# 基金代码前缀(排除): 51x/58x 沪ETF, 15x/16x 深基金LOF, 50x 沪LOF
FUND_PREFIXES = ("51", "58", "50", "15", "16")


def remote_sql(sql, params=None):
    r = requests.post(STOCKDB_URL + "/api/sql",
                      json={"sql": sql, "params": params or []}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"remote_sql {r.status_code}: {r.text[:300]}")
    return r.json()


def remote_insert(table, rows):
    if not rows:
        print(f"  {table}: 无数据")
        return 0
    cols = list(rows[0].keys())
    col_sql = ", ".join(cols)
    n = 0
    for i in range(0, len(rows), 200):
        batch = rows[i:i + 200]
        vals = []
        params = []
        for row in batch:
            ph = ["?"] * len(cols)
            vals.append(f"({', '.join(ph)})")
            params.extend(row.get(c) for c in cols)
        sql = f"INSERT OR REPLACE INTO {table} ({col_sql}) VALUES {', '.join(vals)}"
        r = requests.post(STOCKDB_URL + "/api/sql",
                          json={"sql": sql, "params": params}, timeout=120)
        if r.status_code != 200:
            raise RuntimeError(f"{table} insert {r.status_code}: {r.text[:300]}")
        n += len(batch)
    print(f"  {table}: 写入 {n} 行")
    return n


def ensure_tables():
    ddls = [
        """CREATE TABLE IF NOT EXISTS ths_auction_anomaly (
            date INTEGER, market VARCHAR, ts INTEGER, price DOUBLE,
            amount DOUBLE, code VARCHAR, name VARCHAR, anomaly_type VARCHAR,
            updated_at TIMESTAMP,
            PRIMARY KEY (date, market, code, ts))""",
        """CREATE TABLE IF NOT EXISTS ths_big_order_flow (
            code VARCHAR, ts INTEGER, direction INTEGER, volume DOUBLE,
            amount DOUBLE, bid_price DOUBLE, ask_price DOUBLE,
            updated_at TIMESTAMP,
            PRIMARY KEY (code, ts, amount, direction))""",
        """CREATE TABLE IF NOT EXISTS ths_watchlist (
            group_id INTEGER, group_name VARCHAR, code VARCHAR,
            updated_at TIMESTAMP,
            PRIMARY KEY (group_id, code))""",
    ]
    for d in ddls:
        remote_sql(d)
    print("表就绪: ths_auction_anomaly / ths_big_order_flow / ths_watchlist")


def collect_auction(ths):
    """沪深竞价异动 → rows"""
    today = int(datetime.now(TZ).strftime("%Y%m%d"))
    rows = []
    for mkt in ("USHA", "USZA"):
        r = ths.call_auction_anomaly(mkt)
        data = r.data if r.success else None
        if not isinstance(data, list) or not data:
            print(f"  [警告] {mkt} 竞价异动获取失败: {getattr(r, 'msg', r)}")
            continue
        for e in data:
            if not isinstance(e, dict):
                continue
            rows.append({
                "date": today, "market": mkt, "ts": e.get("时间", 0),
                "price": e.get("价格", 0.0), "amount": e.get("总金额", 0.0),
                "code": e.get("代码", ""), "name": e.get("名称", ""),
                "anomaly_type": e.get("异动类型1", ""),
                "updated_at": _now(),
            })
    return rows


def collect_big_order(ths, codes):
    """大单流逐笔 → rows (仅A股, 每只前5笔; 裸代码转 THS 格式)"""
    rows = []
    for c in codes:
        ths_code = ths_code_of(c)
        if not ths_code:
            continue
        time.sleep(0.3)
        r = ths.big_order_flow(ths_code)
        data = r.data if r.success else None
        if not isinstance(data, list) or not data:
            continue
        for e in data[:5]:
            if not isinstance(e, dict):
                continue
            rows.append({
                "code": c, "ts": e.get("时间", 0),
                "direction": e.get("成交方向", 0), "volume": e.get("成交量", 0.0),
                "amount": e.get("总金额", 0.0),
                "bid_price": e.get("委托买入价", 0.0),
                "ask_price": e.get("委托卖出价", 0.0),
                "updated_at": _now(),
            })
    return rows


def load_watchlist():
    """本地缓存自选股 → rows (稳定, 不依赖网络)"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ths_watchlist_export import parse_all
    groups = parse_all()
    rows = []
    for g in groups:
        for c in g["codes"]:
            rows.append({"group_id": g["id"], "group_name": g["name"],
                         "code": c, "updated_at": _now()})
    return rows


def pick_stock_codes(groups, limit):
    """从自选股中选A股(排除基金), 返回裸6位代码; 清洗脏字节/前缀污染"""
    seen, out = set(), []
    for g in groups:
        for c in g["codes"]:
            c = c[-6:] if len(c) >= 6 else c  # 去前缀污染字节
            if not c.isdigit() or len(c) != 6 or c in seen:
                continue
            if c.startswith(FUND_PREFIXES):
                continue
            seen.add(c)
            out.append(c)
    return out[:limit]


def ths_code_of(code):
    """裸6位代码 → THS 4+6 格式 (6x=沪, 0/3x=深, 8/4/9x=北交所)"""
    if code.startswith("6"):
        return "USHA" + code
    if code.startswith(("0", "3")):
        return "USZA" + code
    if code.startswith(("8", "4", "9")):
        return "USTM" + code
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["all", "watchlist", "thsdk"], default="all")
    ap.add_argument("--max-stocks", type=int, default=25, help="大单流最多股票数")
    args = ap.parse_args()

    ensure_tables()
    watch_rows = load_watchlist()
    remote_insert("ths_watchlist", watch_rows)

    if args.only == "watchlist":
        return

    from thsdk import THS
    with THS() as ths:
        auc = collect_auction(ths)
        remote_insert("ths_auction_anomaly", auc)
        from ths_watchlist_export import parse_all
        grp = parse_all()
        codes = pick_stock_codes(grp, args.max_stocks)
        print(f"  大单流对象: {len(codes)} 只A股 (防风控上限 {args.max_stocks})")
        bo = collect_big_order(ths, codes)
        remote_insert("ths_big_order_flow", bo)

    print("完成")


if __name__ == "__main__":
    main()
