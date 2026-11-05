#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日 Baostock K线增量拉取
- 股票池: SELECT DISTINCT code FROM stock_klines
- 只拉当天日K线数据
- INSERT OR REPLACE 到 stock_klines, source='baostock'
- 降频: 0.3-0.5秒/只 + 每100休10s + 每200休30s
- 已有 baostock 数据的跳过

调度: 每交易日 15:00 由 hermes cron 触发
"""
import logging
import os
import random
import sys
import time
from datetime import date

import baostock as bs

from config import setup_logging, settings
from db import get_conn
LOG_DIR = os.path.expanduser('~/doc/audit')
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, 'daily-kline-baostock.log')

log = logging.getLogger(__name__)

FIELDS = "date,open,high,low,close,preclose,volume,amount,turn,pctChg,peTTM,pbMRQ,isST"
BATCH_COMMIT = 200


def safe_float(v):
    if v and v.strip():
        try:
            return float(v)
        except ValueError:
            return 0.0
    return 0.0


def safe_int(v):
    if v and v.strip():
        try:
            return int(v)
        except ValueError:
            return 0
    return 0


def to_bs_code(code):
    """纯数字code -> baostock格式 sh.{code} / sz.{code}

    判据与后端 backend/app/services/symbol_codec.py 一致：北交所最先判（bj.），
    沪市含 5xx/6xx/9xx（900xxx 沪B）。原写法只看 "6" 开头，会把 510300/588000/
    501xxx 等沪市基金和 900xxx 沪B 全部写成 sz.xxx —— baostock 返空，静默漏补。
    """
    c = str(code).strip()
    if c.startswith(("920", "43", "83", "87", "88")):
        return f"bj.{c}"
    if c[:1] in "569":
        return f"sh.{c}"           # 5xx/58x 沪市基金、6xx 沪市股票、900xxx 沪B
    return f"sz.{c}"               # 000/001/002/003/159/300/301 深市 + 北交所旧码段兜底


def has_today_data(conn, code, today_str):
    """检查是否已有 baostock 来源的今日数据"""
    row = conn.execute(
        "SELECT 1 FROM stock_klines WHERE code=? AND date=? AND source='baostock' LIMIT 1",
        (code, today_str),
    ).fetchone()
    return row is not None


def fetch_today(bs_code, today_str):
    """从 baostock 拉取指定股票今天的数据，成功返列表，失败返 None"""
    try:
        rs = bs.query_history_k_data_plus(
            bs_code, FIELDS,
            start_date=today_str, end_date=today_str,
            frequency="d", adjustflag="2",
        )
        rows = []
        while rs.next():
            row = rs.get_row_data()
            if row and row[0]:
                rows.append(row)
        return rows
    except Exception as e:
        log.warning(f"{bs_code}: baostock查询异常: {e}")
        return None


def save_rows(conn, code, rows):
    """写入 kline 数据到 stock_klines，返回写入行数"""
    n = 0
    for r in rows:
        date_str, o, h, low_v, c, preclose, vol, amt, turn, pct, pe, pb, st = r
        if not date_str:
            continue
        try:
            conn.execute(
                """INSERT OR REPLACE INTO stock_klines
                   (code, date, open, high, low, close, preclose, volume, amount,
                    turnover_rate, pctChg, peTTM, pbMRQ, isST, adjust_type, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'qfq', 'baostock')""",
                (code, date_str,
                 safe_float(o), safe_float(h), safe_float(low_v), safe_float(c),
                 safe_float(preclose), safe_float(vol), safe_float(amt),
                 safe_float(turn), safe_float(pct), safe_float(pe), safe_float(pb),
                 safe_int(st)),
            )
            n += 1
        except Exception as e:
            log.warning(f"  {code} {date_str} 写入失败: {e}")
    return n


def main():
    today_str = date.today().isoformat()
    log.info("=" * 60)
    log.info(f"每日 Baostock K线增量启动 · 日期={today_str}")
    log.info(f"DB: {settings.DB_PATH}")

    with get_conn() as conn:
        codes = [r[0] for r in conn.execute(
            "SELECT DISTINCT code FROM stock_klines ORDER BY code"
        )]
        total = len(codes)
        log.info(f"股票池: {total} 只")

        # 登录 baostock
        lg = bs.login()
        if lg.error_code != "0":
            log.error(f"baostock 登录失败: {lg.error_msg}")
            sys.exit(1)
        log.info("baostock 登录成功")

        t_start = time.time()
        ok = 0        # 成功拉到数据
        empty = 0     # 今日无数据（休市/停牌）
        fail = 0      # 查询异常
        skipped = 0   # 已有 baostock 数据跳过
        new_rows = 0

        try:
            for idx, code in enumerate(codes, 1):
                # 已有 baostock 数据则跳过
                if has_today_data(conn, code, today_str):
                    skipped += 1
                    if idx % 500 == 0:
                        elapsed = time.time() - t_start
                        rate = idx / (elapsed / 60) if elapsed > 0 else 0
                        remaining = total - idx
                        eta_min = remaining / rate if rate > 0 else 0
                        log.info(
                            f"[{idx}/{total}] {code} · 跳过(skipped={skipped}) · "
                            f"{rate:.0f}只/分 · ETA {eta_min:.0f}分"
                        )
                    continue

                bs_code = to_bs_code(code)
                rows = fetch_today(bs_code, today_str)

                n = 0
                if rows is None:
                    fail += 1
                elif not rows:
                    empty += 1
                else:
                    n = save_rows(conn, code, rows)
                    new_rows += n
                    ok += 1

                # 批量提交
                if idx % BATCH_COMMIT == 0:
                    conn.commit()

                # 进度日志
                if idx % 100 == 0 or idx == 1:
                    elapsed = time.time() - t_start
                    rate = idx / (elapsed / 60) if elapsed > 0 else 0
                    remaining = total - idx
                    eta_min = remaining / rate if rate > 0 else 0
                    latest_fmt = today_str
                    log.info(
                        f"[{idx}/{total}] {code} · "
                        f"ok={ok} empty={empty} fail={fail} skip={skipped} · "
                        f"新增={(n if rows else 0)}行 · "
                        f"最新日期={latest_fmt} · {rate:.0f}只/分 · ETA {eta_min:.0f}分"
                    )

                    # 降频（每100休10s，每200休30s）
                    if idx % 100 == 0:
                        time.sleep(10)
                    if idx % 200 == 0:
                        time.sleep(30)

                # 基础降频
                time.sleep(0.3 + random.uniform(0, 0.2))

        except KeyboardInterrupt:
            log.warning("中断退出")
        finally:
            bs.logout()

        conn.commit()
        elapsed = time.time() - t_start
        log.info("-" * 60)
        log.info(
            f"完成 · ok={ok} empty={empty} fail={fail} skip={skipped} · "
            f"写入{new_rows}行 · 耗时{elapsed/60:.1f}分"
        )
        log.info(f"日志: {LOG_PATH}")


if __name__ == '__main__':
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name='daily-kline-baostock.log')
    main()
