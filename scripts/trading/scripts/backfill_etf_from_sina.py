#!/usr/bin/env python3
"""
从新浪拉取9只ETF的2021-01-04 ~ 2023-11-14日K线数据，
补充写入 stock_klines 表。

用法:
    /vol1/1000/appdata/tsp/scripts/trading/scripts/.venv/bin/python3 \\
        /vol1/1000/appdata/tsp/scripts/trading/logs/scripts/backfill_etf_from_sina.py

依赖: 仅标准库（sqlite3, urllib, json, time, sys）
"""

import json
import sqlite3
import sys
import time
import urllib.request

# ── 配置 ──────────────────────────────────────────────
from db import DB_PATH
DB_PATH = DB_PATH  # from db

# 9只上海ETF（纯6位代码，不带市场前缀）
ETF_CODES = [
    "510500",  # 中证500ETF南方
    "512690",  # 酒ETF鹏华
    "512800",  # 银行ETF华宝
    "512070",  # 证券保险ETF易方达
    "512170",  # 医疗ETF华宝
    "512400",  # 有色金属ETF南方
    "515220",  # 煤炭ETF国泰
    "518880",  # 黄金ETF华安
    "512890",  # 红利低波ETF华泰柏瑞
]

START_DATE = "2021-01-04"
END_DATE = "2023-11-14"

# 新浪API（注意 api/json_v2.php，中间是斜杠不是下划线）
SINA_URL = (
    "http://money.finance.sina.com.cn/quotes_service/"
    "api/json_v2.php/CN_MarketData.getKLineData"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}

REQUEST_INTERVAL = 0.6  # 请求间隔（秒），避免被封


def sina_prefix(code: str) -> str:
    """上海代码（5/6开头）→ sh，深圳（0/3开头）→ sz"""
    return "sh" if code.startswith(("5", "6")) else "sz"


def safe_float(v) -> float:
    try:
        return float(v)
    except (ValueError, TypeError):
        return 0.0


def safe_int(v) -> int:
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return 0


def fetch_kline(code: str, datalen: int = 2000) -> list[dict]:
    """从新浪API拉取日K线，返回 [{day, open, high, low, close, volume}, ...]"""
    prefix = sina_prefix(code)
    params = (
        f"symbol={prefix}{code}&scale=240&ma=no&datalen={datalen}"
    )
    url = f"{SINA_URL}?{params}"

    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", errors="replace")

    data = json.loads(text)
    if not isinstance(data, list):
        print(f"  ⚠ {code}: 返回数据格式异常: {type(data).__name__}")
        return []
    return data


def main():
    print(f"=" * 60)
    print(f"ETF日K线回填 · 新浪源")
    print(f"日期范围: {START_DATE} ~ {END_DATE}")
    print(f"ETF数量: {len(ETF_CODES)}")
    print(f"=" * 60)

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    cur = conn.cursor()

    total_inserted = 0
    total_skipped = 0
    results = []

    for idx, code in enumerate(ETF_CODES, 1):
        print(f"\n[{idx}/{len(ETF_CODES)}] {code} ... ", end="", flush=True)

        try:
            raw_data = fetch_kline(code)
        except Exception as e:
            print(f"❌ 请求失败: {e}")
            results.append((code, 0, "N/A", "N/A", f"FETCH_ERROR: {e}"))
            time.sleep(REQUEST_INTERVAL)
            continue

        if not raw_data:
            print("⚠ 无数据")
            results.append((code, 0, "N/A", "N/A", "EMPTY"))
            time.sleep(REQUEST_INTERVAL)
            continue

        # 过滤日期范围并转换为插入行
        rows = []
        date_min = None
        date_max = None

        for item in raw_data:
            day = item.get("day", "")
            if day < START_DATE or day > END_DATE:
                continue
            if date_min is None or day < date_min:
                date_min = day
            if date_max is None or day > date_max:
                date_max = day
            rows.append((
                code,
                day,
                safe_float(item.get("open")),
                safe_float(item.get("high")),
                safe_float(item.get("low")),
                safe_float(item.get("close")),
                safe_int(item.get("volume")),
                "qfq",   # adjust_type
                "sina",  # source
            ))

        if not rows:
            print("⚠ 范围内无数据")
            results.append((code, 0, "N/A", "N/A", "NO_DATA_IN_RANGE"))
            time.sleep(REQUEST_INTERVAL)
            continue

        # 批量写入
        insert_sql = """
            INSERT OR REPLACE INTO etf_klines
                (code, date, open, high, low, close, volume, adjust_type, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """

        cur.executemany(insert_sql, rows)
        conn.commit()

        inserted = len(rows)
        total_inserted += inserted
        print(f"✓ {inserted} 行 ({date_min} ~ {date_max})")
        results.append((code, inserted, date_min, date_max, "OK"))

        time.sleep(REQUEST_INTERVAL)

    # ── 汇总 ──────────────────────────────────────
    print(f"\n{'=' * 60}")
    print(f"回填完成")
    print(f"{'=' * 60}")
    print(f"{'ETF代码':<10} {'新增行数':<10} {'起始日期':<14} {'结束日期':<14} {'状态'}")
    print(f"{'-' * 60}")
    for code, cnt, dmin, dmax, status in results:
        print(f"{code:<10} {cnt:<10} {dmin:<14} {dmax:<14} {status}")
    print(f"{'-' * 60}")
    print(f"总计新增: {total_inserted} 行")
    print(f"DB路径: {DB_PATH}")

    conn.close()
    return 0 if total_inserted > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
