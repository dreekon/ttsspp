#!/usr/bin/env python3
"""
回填 ETF 日K线到 etf_klines 表
目标: 159845(中证1000ETF), 513060(恒生医疗ETF), 513500(标普500ETF)
数据源: 同花顺 API (d.10jqka.com.cn)
"""
import os
import re
import json
import time
from datetime import datetime
from db import get_conn
import logging
from config import setup_logging
from retry_utils import requests_get as _retry_get

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")

HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
YEARS = range(2021, 2027)  # 2021-2026

def parse_ths_data(text):
    """解析同花顺 JSONP 数据，返回 [(date,open,high,low,close,volume,amount), ...]"""
    m = re.search(r'\{[^{]*"data"\s*:\s*"[^"]*"[^}]*\}', text)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        log.exception('parse_ths_data: JSON解析失败')
        return None
    data_str = obj.get('data', '')
    if not data_str:
        return []
    rows = []
    for line in data_str.split(';'):
        if not line.strip():
            continue
        parts = line.split(',')
        if len(parts) < 8:
            continue
        try:
            date_raw = parts[0]
            date_fmt = f"{date_raw[0:4]}-{date_raw[4:6]}-{date_raw[6:8]}"
            rows.append((
                date_fmt,
                float(parts[1]), float(parts[2]), float(parts[3]), float(parts[4]),
                float(parts[5]) if parts[5] else 0.0,
                float(parts[6]) if parts[6] else 0.0,
            ))
        except (ValueError, IndexError, TypeError):
            log.exception('parse_ths_data: 行解析失败: %s', line)
            continue
    return rows

def fetch_year(code, year):
    """拉取单年数据"""
    url = f"https://d.10jqka.com.cn/v6/line/hs_{code}/00/{year}.js"
    try:
        text = _retry_get(url, headers=HEADERS, timeout=15, retries=3)
        if text is None:
            return None
        rows = parse_ths_data(text)
        if rows is None:
            log.warning(f"  {code} {year}: parse error")
            return None
        return rows
    except Exception as e:
        log.warning(f"  {code} {year}: {e}")
        return None

def backfill(code, name):
    log.info(f"\n{'─'*40}")
    log.info(f"── {code} {name} ──")
    with get_conn() as conn:
        cur = conn.cursor()
        
        total_new = 0
        for year in YEARS:
            # Check if we already have data for this year
            cur.execute("SELECT COUNT(*) FROM etf_klines WHERE code=? AND date>=? AND date<=?",
                        (code, f"{year}-01-01", f"{year}-12-31"))
            existing = cur.fetchone()[0]
            if existing > 0:
                log.info(f"  {year}: {existing} rows already exist, skip")
                continue
            
            rows = fetch_year(code, year)
            if not rows:
                log.warning(f"  {year}: no data")
                continue
            
            n = 0
            for r in rows:
                try:
                    cur.execute(
                        "INSERT OR REPLACE INTO etf_klines(code,date,open,high,low,close,volume,amount) VALUES(?,?,?,?,?,?,?,?)",
                        (code, *r)
                    )
                    n += 1
                except Exception as e:
                    log.error(f"  DB error for {r[0]}: {e}")
            total_new += n
            log.info(f"  {year}: inserted {n} rows")
            time.sleep(0.3)  # 降频
        
        # Verify
        cur.execute("SELECT MIN(date), MAX(date), COUNT(*) FROM etf_klines WHERE code=?", (code,))
        r = cur.fetchone()
        log.info(f"  Result: {r[2]} rows, {r[0]} ~ {r[1]}")
    return total_new

setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="backfill-etf-klines.log")

t1 = backfill("159845", "中证1000ETF")
t2 = backfill("513060", "恒生医疗ETF")
t3 = backfill("513500", "标普500ETF")
log.info(f"\n总计: {t1 + t2 + t3} 行新增")
