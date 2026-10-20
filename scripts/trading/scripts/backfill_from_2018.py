#!/usr/bin/env python3
"""
全量回填：从 baostock 拉取 2016-01-01 ~ 2017-12-31 的日K线数据写入 stock_klines。

Step 1: 用 baostock query_all_stock() 获取上市股票列表
Step 2: 对每只上市股票拉取 2016-01-01 ~ 2017-12-31 全部日K线
Step 3: INSERT OR REPLACE 写入 stock_klines
"""
import os
import sys
import time
import logging

import baostock as bs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import get_conn
from config import setup_logging

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "backfill-baostock-2016.log")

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
    """纯数字code -> baostock格式 sh.{code} / sz.{code}"""
    if code.startswith(("6", "5", "9")):
        return f"sh.{code}"
    return f"sz.{code}"


def get_listed_stocks(day=None):
    """获取上市股票列表。day 默认为查询日期，None 则用目标区间中间日"""
    if day is None:
        day = "2017-01-01"
    rs = bs.query_all_stock(day=day)
    listed = []
    while rs.next():
        row = rs.get_row_data()
        raw_code = row[0]
        trade_status = row[1]
        code = raw_code.split(".")[1] if "." in raw_code else raw_code
        prefix = raw_code.split(".")[0]
        is_stock = (
            (prefix == "sh" and code.startswith(("6", "5"))) or
            (prefix == "sz" and code.startswith(("0", "1", "2", "3")))
        )
        if not is_stock:
            continue
        if trade_status == "1":
            listed.append(code)
    return listed


def fetch_kline(bs_code, start_date, end_date):
    """从 baostock 拉取指定股票的全部日K线"""
    try:
        rs = bs.query_history_k_data_plus(
            bs_code, FIELDS,
            start_date=start_date, end_date=end_date,
            frequency="d", adjustflag="2",
        )
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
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
    start_date = "2016-01-01"
    end_date = "2017-12-31"

    log.info("=" * 60)
    log.info(f"全量回填 baostock 日K线 · {start_date} ~ {end_date}")
    log.info(f"日志: {LOG_PATH}")

    # 登录 baostock
    lg = bs.login()
    if lg.error_code != "0":
        log.error(f"baostock 登录失败: {lg.error_msg}")
        sys.exit(1)
    log.info("baostock 登录成功")

    # Step 1: 从 DB 获取已有股票列表（不重新查 baostock 上市列表）
    with get_conn() as conn:
        rows = conn.execute("SELECT DISTINCT code FROM stock_klines ORDER BY code").fetchall()
    listed_stocks = [r[0] for r in rows]
    total = len(listed_stocks)
    log.info(f"DB 已有股票: {total} 只，补充 {start_date} ~ {end_date} 数据")

    with get_conn() as conn:
        conn.execute("PRAGMA synchronous=OFF")

        # 第二轮补充 2016~2018，不退市清理

        t_start = time.time()
        ok = 0        # 成功拉到数据
        empty = 0     # 无数据
        fail = 0      # 查询异常
        new_rows = 0

        for idx, code in enumerate(listed_stocks, 1):
            # 全量重拉，覆盖旧数据
            bs_code = to_bs_code(code)
            rows = fetch_kline(bs_code, start_date, end_date)
            if rows is None:
                fail += 1
                continue
            if not rows:
                empty += 1
                continue
            n = save_rows(conn, code, rows)
            new_rows += n
            ok += 1

            # 批量提交
            if idx % BATCH_COMMIT == 0:
                conn.commit()

            # 进度日志（每100只）
            if idx % 100 == 0 or idx == 1:
                elapsed = time.time() - t_start
                rate = idx / (elapsed / 60) if elapsed > 0 else 0
                remaining = total - idx
                eta_min = remaining / rate if rate > 0 else 0
                pct = idx / total * 100
                bar_len = 20
                filled = int(bar_len * idx / total)
                bar = "█" * filled + "░" * (bar_len - filled)
                print(
                    f"\r进度: |{bar}| {idx}/{total} ({pct:.1f}%) · "
                    f"ok={ok}空={empty}错={fail} · "
                    f"新增={n}行 · "
                    f"{rate:.0f}只/分 · ETA {eta_min:.0f}分  ",
                    end="", flush=True
                )
                log.info(
                    f"[{idx}/{total}] {code} · "
                    f"ok={ok} empty={empty} fail={fail} · "
                    f"新增={n}行 · "
                    f"{rate:.0f}只/分 · ETA {eta_min:.0f}分"
                )

            # 无降频（Baostock 不限 IP）
            # time.sleep(0.1)

        bs.logout()
        conn.commit()

        elapsed = time.time() - t_start
        row_cnt = conn.execute("SELECT COUNT(*) FROM stock_klines").fetchone()[0]
        min_d = conn.execute("SELECT MIN(date) FROM stock_klines").fetchone()[0]
        max_d = conn.execute("SELECT MAX(date) FROM stock_klines").fetchone()[0]

        log.info("=" * 60)
        log.info(f"完成！耗时 {elapsed/60:.1f} 分")
        log.info(
            f"ok={ok} empty={empty} fail={fail} · "
            f"新增行={new_rows:,} · DB总行={row_cnt:,}"
        )
        log.info(f"日期范围: {min_d} ~ {max_d}")


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="backfill-baostock-2018.log")
    main()
