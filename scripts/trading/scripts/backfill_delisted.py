#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
backfill_delisted.py — 一次性回填退市股票清单（749只）到远程 StockDB

数据源：LGDB KV 服务 http://10.10.10.10:7899（HTTP GET 直查，无鉴权）
- 请求：?cmd=vals&t=退市&k1=all:  （注意 k1 必须是 "all:" 带冒号，实测 k1=all 返回空）
- 返回：JSON 数组，749 个 6 位股票代码，**含重复**（同一 code 可能多条），去重后唯一 339 只

写入：远程 StockDB http://10.10.10.10:8000（POST /api/sql）
- 建表 delisted_stocks(code VARCHAR PRIMARY KEY, name VARCHAR, source VARCHAR DEFAULT 'lgdb')
- name 从 stocks 表关联（可能为 NULL，NULL 也插入）
- INSERT OR REPLACE 幂等，可重复执行

用法：python3 backfill_delisted.py
结束打印 count 总数，要求 = 749
"""
import logging
import os
import time
import urllib.parse

import requests

log = logging.getLogger(__name__)

LGDB_URL = os.environ.get("LGDB_URL", "http://10.10.10.10:7899")
STOCKDB_URL = "http://10.10.10.10:8000"
EXPECTED_COUNT = 339  # LGDB 原始 749 条含重复，去重后唯一 339 只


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


def fetch_delisted_codes():
    """从 LGDB 拉全部退市股票 code，去重后返回唯一集合（实测原始 749 条含重复，唯一 339）"""
    url = f"{LGDB_URL}/?cmd=vals&t={urllib.parse.quote('退市')}&k1=all:"
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    codes = sorted({str(c) for c in r.json()})
    log.info("LGDB 退市清单拉取: 原始 %d 条, 去重后 %d 只", len(r.json()), len(codes))
    return codes


def fetch_names(codes):
    """从远程 stocks 表关联名称，返回 {code: name}（查不到的 code 不在 dict 中，插入 NULL）"""
    name_map = {}
    for i in range(0, len(codes), 500):
        chunk = codes[i:i + 500]
        ph = ",".join("?" for _ in chunk)
        rows = stockdb_sql(
            f"SELECT code, name FROM stocks WHERE code IN ({ph})", params=chunk, max_rows=500000
        )
        for code, name in rows:
            name_map[str(code)] = name
        time.sleep(0.2)
    return name_map


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stockdb_sql(
        "CREATE TABLE IF NOT EXISTS delisted_stocks "
        "(code VARCHAR PRIMARY KEY, name VARCHAR, source VARCHAR DEFAULT 'lgdb')",
        max_rows=100,
    )
    codes = fetch_delisted_codes()
    name_map = fetch_names(codes)

    # 批量 INSERT（50/批），减少 HTTP 往返
    inserted = 0
    for i in range(0, len(codes), 50):
        batch = codes[i:i + 50]
        ph = ",".join("(?, ?, 'lgdb')" for _ in batch)
        params = []
        for code in batch:
            params.append(code)
            params.append(name_map.get(code))  # 可能为 None，也插入
        stockdb_sql(
            f"INSERT OR REPLACE INTO delisted_stocks (code, name, source) VALUES {ph}",
            params=params,
            max_rows=100,
        )
        inserted += len(batch)

    rows = stockdb_sql("SELECT count(*) FROM delisted_stocks", max_rows=10)
    total = int(rows[0][0])
    log.info("回填完成: 插入 %d 条, 表内 count=%d (要求=%d)", inserted, total, EXPECTED_COUNT)
    print(f"count={total}")


if __name__ == "__main__":
    main()
