#!/usr/bin/env python3
"""
baostock 日K线回填：只补 2018-2020 缺失年份
已有 2021+ 数据不动，source='baostock' 标记
"""
import os, sys, time, logging, random
from datetime import datetime, timedelta
import baostock as bs
from db import get_conn
from config import setup_logging, settings

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "backfill-baostock.log")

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


def get_all_stocks(conn):
    """从DB获取已有股票代码列表"""
    rows = conn.execute(
        "SELECT DISTINCT code FROM stock_klines WHERE code != '' ORDER BY code"
    ).fetchall()
    return [r[0] for r in rows]


def backfill(conn, code):
    """补 2018-2020 数据"""
    bs_code = f"sh.{code}" if code.startswith(("5", "6")) else f"sz.{code}"
    try:
        rs = bs.query_history_k_data_plus(
            bs_code, FIELDS,
            start_date="2018-01-01", end_date="2020-12-31",
            frequency="d", adjustflag="2",
        )
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
    except Exception as e:
        return 0, str(e)

    if not rows:
        return 0, "empty"

    n = 0
    for r in rows:
        date, o, h, l, c, preclose, vol, amt, turn, pct, pe, pb, st = r
        if not date:
            continue
        try:
            conn.execute(
                """INSERT OR REPLACE INTO stock_klines
                   (code, date, open, high, low, close, preclose, volume, amount,
                    turnover_rate, pctChg, peTTM, pbMRQ, isST, adjust_type, source)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'qfq', 'baostock')""",
                (code, date,
                 safe_float(o), safe_float(h), safe_float(l), safe_float(c),
                 safe_float(preclose), safe_float(vol), safe_float(amt),
                 safe_float(turn), safe_float(pct), safe_float(pe), safe_float(pb),
                 safe_int(st)),
            )
            n += 1
        except Exception as e:
            log.warning(f"  {code} {date} 写入失败: {e}")
    return n, "ok"


def main():
    log.info("=" * 60)
    log.info(f"baostock 日K线回填 · 2018-2020")
    log.info(f"DB: {settings.DB_PATH}")

    with get_conn() as conn:
        conn.execute("PRAGMA synchronous=OFF")

        stocks = get_all_stocks(conn)
        total = len(stocks)
        log.info(f"股票总数: {total}")

        lg = bs.login()
        if lg.error_code != "0":
            log.error(f"baostock 登录失败: {lg.error_msg}")
            sys.exit(1)

        t_start = time.time()
        ok = fail = empty = skipped = 0
        total_new = 0

        for idx, code in enumerate(stocks, 1):
            # 跳过已有 baostock 数据的
            has = conn.execute(
                "SELECT 1 FROM stock_klines WHERE code=? AND source='baostock' LIMIT 1",
                (code,),
            ).fetchone()
            if has:
                skipped += 1
                if idx % 500 == 0:
                    log.info(f"[{idx}/{total}] 跳过(skipped={skipped})")
                continue

            n, status = backfill(conn, code)
            if n > 0:
                ok += 1
                total_new += n
            elif status == "empty":
                empty += 1
            else:
                fail += 1

            if idx % BATCH_COMMIT == 0:
                conn.commit()

            if idx % 300 == 0 or idx == 1:
                elapsed = time.time() - t_start
                rate = idx / (elapsed / 60) if elapsed > 0 else 0
                remaining = total - idx
                eta = remaining / rate if rate > 0 else 0
                log.info(
                    f"[{idx}/{total}] {code} 新增={n:>3}行 "
                    f"ok={ok} empty={empty} fail={fail} skip={skipped} "
                    f"速率={rate:.0f}只/分 ETA={eta:.0f}分 累计新增={total_new:,}"
                )

            time.sleep(0.3 + random.uniform(0, 0.2))

        bs.logout()
        elapsed = time.time() - t_start
        row_cnt = conn.execute("SELECT COUNT(*) FROM stock_klines").fetchone()[0]
        min_d = conn.execute("SELECT MIN(date) FROM stock_klines").fetchone()[0]
        max_d = conn.execute("SELECT MAX(date) FROM stock_klines").fetchone()[0]
        log.info("=" * 60)
        log.info(f"完成！耗时 {elapsed/60:.1f} 分")
        log.info(f"已补: {ok} 空: {empty} 失败: {fail} 跳过(已有baostock): {skipped}")
        log.info(f"新增行: {total_new:,}  DB总行: {row_cnt:,}")
        log.info(f"日期范围: {min_d} ~ {max_d}")


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="backfill-baostock.log")
    main()
    