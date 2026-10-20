#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日K线增量采集（统一版 -> daily_kline）
- 个股 → Baostock QFQ → daily_kline（统一K线表）
- ETF → 新浪不复权 → daily_kline（统一K线表）

调度: 每交易日 18:00 由 hermes cron 触发
"""
import json
import logging
import os
import random
import re
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime

from config import setup_logging, settings
from db import DB_PATH
import duckdb
from db import get_conn

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "daily-kline-incremental.log")

log = logging.getLogger(__name__)

# Baostock 字段
BS_FIELDS = "date,open,high,low,close,preclose,volume,amount,turn,pctChg,peTTM,pbMRQ,isST"

# 新浪配置
SINA_URL = (
    "http://money.finance.sina.com.cn/quotes_service/"
    "api/json_v2.php/CN_MarketData.getKLineData"
)
SINA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}
SINA_INTERVAL = 0.6


# ── 工具函数 ──────────────────────────────────────────────

def safe_float(v):
    if v and v.strip():
        try: return float(v)
        except ValueError: return 0.0
    return 0.0


def safe_int(v):
    if v and v.strip():
        try: return int(float(v))
        except ValueError: return 0
    return 0


def to_bs_code(code):
    """纯数字code -> baostock格式 sh.{code} / sz.{code}"""
    if code.startswith(("6", "5")):
        return f"sh.{code}"
    return f"sz.{code}"


def sina_prefix(code):
    """上海（5/6开头）→ sh，深圳 → sz"""
    return "sh" if code.startswith(("5", "6")) else "sz"


def is_etf(code):
    """判断是否为ETF/LOF"""
    return code.startswith(("15", "16", "51", "56", "58"))


def table_exists(conn, table):
    """DuckDB 表是否存在"""
    try:
        conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        return True
    except Exception:
        return False


def load_pool(conn, code_type):
    """读取个股/ETF池：优先本地 stocks 表，缺失/为空则回退远程 StockDB /api/sql"""
    try:
        rows = conn.execute(
            "SELECT DISTINCT code FROM stocks WHERE type=? ORDER BY code",
            (code_type,),
        ).fetchall()
        codes = [r[0] for r in rows]
        if codes:
            return codes
        log.info(f"本地 stocks 无 type='{code_type}' 数据，尝试远程 StockDB")
    except Exception as e:
        log.warning(f"本地 stocks 查询失败({e})，尝试远程 StockDB")
    try:
        from stockdb_client import stockdb_sql
        data = stockdb_sql(
            f"SELECT DISTINCT code FROM stocks WHERE type='{code_type}' ORDER BY code",
            max_rows=20000,
        )
        return [str(r[0]) for r in (data.get("rows") or [])]
    except Exception as e:
        log.warning(f"远程 StockDB 池查询失败: {e}")
        return []


# ── Baostock 个股采集 ─────────────────────────────────────

def bs_has_today(conn, code, today_str):
    row = conn.execute(
        "SELECT 1 FROM daily_kline WHERE code=? AND date=? AND source='baostock' LIMIT 1",
        (code, today_str.replace("-", "")),
    ).fetchone()
    return row is not None


def _bs_save(conn, code, rows):
    """写入个股K线到daily_kline（统一K线表）"""
    n = 0
    for r in rows:
        date_str, o, h, low_v, c, preclose, vol, amt, turn, pct, pe, pb, st = r
        if not date_str:
            continue
        try:
            if not _validate_kline(code, date_str, safe_float(o), safe_float(h),
                                     safe_float(low_v), safe_float(c), safe_float(vol), safe_float(pct)):
                continue
            date_int = int(date_str.replace("-", ""))
            conn.execute(
                """INSERT OR REPLACE INTO daily_kline
                   (code, date, name, open, high, low, close, volume, amount,
                    pct_chg, amplitude, turnover, vol_ratio,
                    pe_ttm, pb, total_mv, float_mv, total_share, float_share,
                    is_st, pre_close, source)
                   VALUES (?,?,?,?,?,?,?,?,?, ?,0,?,NULL, ?,?,NULL,NULL,NULL,NULL, ?,?, 'baostock')""",
                (code, date_int, None,
                 safe_float(o), safe_float(h), safe_float(low_v), safe_float(c),
                 safe_float(vol), safe_float(amt),
                 safe_float(pct), safe_float(turn),
                 safe_float(pe), safe_float(pb),
                 safe_int(st), safe_float(preclose)),
            )
            n += 1
        except Exception as e:
            log.warning(f"  {code} {date_str} 写入失败: {e}")
    return n


# ── 新浪 ETF 采集 ─────────────────────────────────────────

def sina_has_today(conn, code, today_str):
    row = conn.execute(
        "SELECT 1 FROM daily_kline WHERE code=? AND date=? AND source='sina' LIMIT 1",
        (code, today_str.replace("-", "")),
    ).fetchone()
    return row is not None


def sina_fetch(code, datalen=2000):
    prefix = sina_prefix(code)
    params = f"symbol={prefix}{code}&scale=240&ma=no&datalen={datalen}"
    url = f"{SINA_URL}?{params}"
    req = urllib.request.Request(url, headers=SINA_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    data = json.loads(text)
    if not isinstance(data, list):
        log.warning(f"{code}: 新浪返回格式异常: {type(data).__name__}")
        return []
    return data


def sina_save(conn, code, rows):
    sql = """INSERT OR REPLACE INTO daily_kline
               (code, date, name, open, high, low, close, volume, amount,
                pct_chg, amplitude, turnover, vol_ratio,
                pe_ttm, pb, total_mv, float_mv, total_share, float_share,
                is_st, pre_close, source)
               VALUES (?,?,?,?,?,?,?,?,?, ?,0,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL, 0,?, 'sina')"""
    n = 0
    for r in rows:
        # 新浪返回: day, open, high, low, close, volume
        date_str = r.get("day", "")
        if not date_str:
            continue
        o = safe_float(r.get("open", 0))
        h = safe_float(r.get("high", 0))
        low_v = safe_float(r.get("low", 0))
        c = safe_float(r.get("close", 0))
        vol = safe_float(r.get("volume", 0))
        date_int = int(date_str.replace("-", ""))
        # 查前一日 close 做 preclose/pctChg
        prev = conn.execute(
            "SELECT close FROM daily_kline WHERE code=? AND date<? ORDER BY date DESC LIMIT 1",
            (code, date_int),
        ).fetchone()
        if prev and prev[0] and prev[0] != 0:
            pc = prev[0]
            pct = round((c - pc) / pc * 100, 4)
        else:
            pc = None
            pct = None
        try:
            if not _validate_kline(code, date_str, o, h, low_v, c, vol, pct):
                continue
            conn.execute(sql, (code, date_int, None, o, h, low_v, c, vol, 0.0, pct, pc))
            n += 1
        except Exception as e:
            log.warning(f"  {code} {date_str} 写入失败: {e}")
    return n


# ── 天天基金 净值采集 ──

S8_ETF_CODES = [
    '159915','510300','588000','513100','513030','513520',
    '513310','501225','513290','518880','159985','160723',
    '512890','161716','511880',
]

def collect_nav(conn, codes=S8_ETF_CODES):
    """从天天基金采集ETF/LOF净值，存入 etf_nav 表"""
    today = date.today().strftime("%Y-%m-%d")
    n = 0
    for code in codes:
        # 已有当日净值则跳过
        r = conn.execute(
            "SELECT 1 FROM etf_nav WHERE code=? AND date=? LIMIT 1",
            (code, today),
        ).fetchone()
        if r:
            continue
        try:
            result = subprocess.run(
                ['curl', '-s',
                 f'https://fund.eastmoney.com/pingzhongdata/{code}.js',
                 '-H', 'Referer: https://fund.eastmoney.com/',
                 '--connect-timeout', '10', '--max-time', '20'],
                capture_output=True, text=True, timeout=25)
            m = re.search(r'Data_netWorthTrend = (\[.*?\]);', result.stdout, re.DOTALL)
            if not m:
                log.warning(f"  {code}: 净值解析失败")
                continue
            data = json.loads(m.group(1))
            if not data:
                continue
            latest = data[-1]
            ts = latest['x'] / 1000
            nav_date = datetime.fromtimestamp(ts).strftime('%Y-%m-%d')
            nav = latest['y']
            acc_nav = latest.get('equityReturn', None)
            conn.execute(
                "INSERT OR REPLACE INTO etf_nav (code, date, nav, acc_nav, source, created_at) "
                "VALUES (?,?,?,?, 'eastmoney', strftime(now(), '%Y-%m-%d %H:%M:%S'))",
                (code, nav_date, nav, acc_nav),
            )
            n += 1
            log.info(f"  {code}: {nav_date} 净值={nav}")
        except Exception as e:
            log.warning(f"  {code}: 异常 {e}")
        time.sleep(1)
    conn.commit()
    log.info(f"净值采集完成: {n}/{len(codes)} 只")
    return n


# ── 主流程 ────────────────────────────────────────────────


def _validate_kline(code, date_str, o, h, l, c, vol, pct=None):
    """校验K线数据合理性，返回 True/False"""
    if c <= 0:
        log.warning(f"  {code} {date_str}: close={c} <= 0，跳过")
        return False
    if h < l:
        log.warning(f"  {code} {date_str}: high={h} < low={l}，跳过")
        return False
    if o < l or o > h:
        log.warning(f"  {code} {date_str}: open={o} 不在 [{l}, {h}] 范围内，跳过")
        return False
    if vol < 0:
        log.warning(f"  {code} {date_str}: volume={vol} < 0，跳过")
        return False
    if pct is not None and abs(pct) > 50:
        log.warning(f"  {code} {date_str}: pctChg={pct:.2f}% 异常（>50%），跳过")
        return False
    return True



def main():
    today = datetime.now()
    today_str = today.strftime("%Y-%m-%d")

    log.info("=" * 60)
    log.info(f"每日K线增量采集启动 · {today_str}")
    log.info(f"个股→Baostock(QFQ)→daily_kline | ETF→新浪(不复权)→daily_kline")
    log.info(f"日志: {LOG_PATH}")

    # 远程 StockDB（K线数据源已迁远程；本地仅回退）
    _cm = get_conn()
    conn = _cm.__enter__()

    # 本地库已是 DuckDB；daily_kline 表缺失时（K线数据源已迁远程 StockDB）优雅空跑
    has_kline = table_exists(conn, "daily_kline")
    if not has_kline:
        log.warning("本地库缺少 daily_kline 表，跳过个股/ETF K线采集（K线数据在远程 StockDB）")
    stock_codes = load_pool(conn, "stock") if has_kline else []
    etf_codes = load_pool(conn, "fund") if has_kline else []

    # ── 1. 个股 Baostock（独立try/except，失败不影响ETF）──
    try:
        # 主线程预筛：只采今天还没数据的
        pending = [c for c in stock_codes if not bs_has_today(conn, c, today_str)]
        log.info(f"个股池: {len(stock_codes)} 只, 待采: {len(pending)} 只")

        t_start = time.time()
        ok = empty = fail = skipped = new_rows = 0
        total = len(stock_codes)

        # 单线程顺序查询（Baostock 非线程安全，单线程更稳定）
        import baostock as bs
        lg = bs.login()
        if lg.error_code != '0':
            log.error(f"Baostock 登录失败: {lg.error_msg}")
            raise RuntimeError(f"Baostock login failed: {lg.error_msg}")
        log.info(f"Baostock 登录成功 · 待采 {len(pending)} 只个股")

        for idx, code in enumerate(pending, 1):
            try:
                bs_code = to_bs_code(code)
                rs = bs.query_history_k_data_plus(
                    bs_code, BS_FIELDS,
                    start_date=today_str, end_date=today_str,
                    frequency="d", adjustflag="2",
                )
                rows = []
                while rs.next():
                    row = rs.get_row_data()
                    if row and row[0]:
                        rows.append(row)
                if rows:
                    n = _bs_save(conn, code, rows)
                    new_rows += n
                    ok += 1
                else:
                    empty += 1
            except Exception as e:
                log.warning(f"{code}: Baostock查询异常: {e}")
                fail += 1

            if idx % 50 == 0 or idx == len(pending):
                elapsed = time.time() - t_start
                rate = idx / (elapsed / 60) if elapsed > 0 else 0
                eta_min = (len(pending) - idx) / rate if rate > 0 else 0
                log.info(
                    f"[个股 {idx}/{len(pending)}] {code} · "
                    f"ok={ok} empty={empty} fail={fail} skip={skipped} · "
                    f"新增={new_rows}行 · {rate:.0f}只/分 · ETA {eta_min:.0f}分"
                )

            time.sleep(0.08 + random.uniform(0, 0.03))

        bs.logout()
        conn.commit()
        elapsed1 = time.time() - t_start
        log.info(f"个股采集完成 · 耗时 {elapsed1/60:.1f} 分 · 新增 {new_rows} 行")
        log.info(f"个股: ok={ok} empty={empty} fail={fail} skip={skipped}")

        elapsed1 = time.time() - t_start
        log.info(f"个股采集完成 · 耗时 {elapsed1/60:.1f} 分 · 新增 {new_rows} 行")
        log.info(f"个股: ok={ok} empty={empty} fail={fail} skip={skipped}")
    except Exception as e:
        log.error(f"个股采集异常: {e}，继续ETF采集")
        elapsed1 = 0
        new_rows = 0
        ok = empty = fail = skipped = 0

    # ── 2. ETF 新浪（独立于个股，个股失败不影响ETF）──
    log.info(f"ETF池: {len(etf_codes)} 只")

    t_start2 = time.time()
    ok2 = empty2 = fail2 = skipped2 = new_rows2 = 0
    total2 = len(etf_codes)

    for idx, code in enumerate(etf_codes, 1):
        if sina_has_today(conn, code, today_str):
            skipped2 += 1
            continue

        try:
            raw = sina_fetch(code)
        except Exception as e:
            log.warning(f"{code}: 新浪请求失败: {e}")
            fail2 += 1
            time.sleep(SINA_INTERVAL)
            continue

        if not raw:
            empty2 += 1
        else:
            # 只取今天的
            today_rows = [r for r in raw if r.get("day") == today_str]
            if today_rows:
                n = sina_save(conn, code, today_rows)
                new_rows2 += n
                ok2 += 1
            else:
                empty2 += 1

        if idx % 50 == 0 or idx == total2:
            elapsed2 = time.time() - t_start2
            rate2 = idx / (elapsed2 / 60) if elapsed2 > 0 else 0
            log.info(
                f"[ETF {idx}/{total2}] {code} · "
                f"ok={ok2} empty={empty2} fail={fail2} skip={skipped2} · "
                f"新增={new_rows2}行 · {rate2:.0f}只/分"
            )

        time.sleep(SINA_INTERVAL)
    log.info(f"ETF:  ok={ok2} empty={empty2} fail={fail2} skip={skipped2}")

    # ── 3. ETF/LOF 净值采集（S8池）──
    log.info("=" * 60)
    log.info("S8 池净值采集开始...")
    if not table_exists(conn, "etf_nav"):
        log.warning("本地库缺少 etf_nav 表，跳过净值采集（净值数据在远程 StockDB）")
        nav_n = 0
    else:
        try:
            nav_n = collect_nav(conn)
        except Exception as e:
            log.warning(f"净值采集异常: {e}")
            nav_n = 0

    conn.close()

    elapsed2 = time.time() - t_start2
    log.info("=" * 60)
    log.info(f"完成！个股耗时 {elapsed1/60:.1f} 分({new_rows}行) · "
             f"ETF耗时 {elapsed2/60:.1f} 分({new_rows2}行)")
    log.info(f"个股: ok={ok} empty={empty} fail={fail} skip={skipped}")
    log.info(f"ETF:  ok={ok2} empty={empty2} fail={fail2} skip={skipped2}")
    if nav_n:
        log.info(f"净值: {nav_n} 只更新")

    # 正常退出（单线程模式，无残留线程问题）


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="daily-kline-incremental.log")
    main()
