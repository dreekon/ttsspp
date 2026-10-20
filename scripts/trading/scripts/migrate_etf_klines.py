#!/usr/bin/env python3
"""
迁移 etf_klines（同花顺源）数据到 stock_klines。

代码映射：etf_klines 和 stock_klines 都用纯6位代码，直接映射。
已有数据用 INSERT OR REPLACE 覆盖（优先用同花顺数据）。
"""
import os
import sys
import time
import logging
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import get_conn
from config import setup_logging

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "migrate-etf-klines.log")

log = logging.getLogger(__name__)
BATCH_COMMIT = 500


def main():
    log.info("=" * 60)
    log.info("迁移 etf_klines → stock_klines")

    with get_conn() as conn:
        # 1. 统计 etf_klines
        total_rows = conn.execute("SELECT COUNT(*) FROM etf_klines").fetchone()[0]
        total_codes = conn.execute("SELECT COUNT(DISTINCT code) FROM etf_klines").fetchone()[0]
        min_d = conn.execute("SELECT MIN(date) FROM etf_klines").fetchone()[0]
        max_d = conn.execute("SELECT MAX(date) FROM etf_klines").fetchone()[0]
        log.info(f"etf_klines: {total_codes}只, {min_d}~{max_d}, {total_rows:,}行")

        # 2. 查 stock_klines 中已有 etf_klines 数据的情况
        overlap = conn.execute("""
            SELECT COUNT(*) FROM etf_klines e
            WHERE EXISTS (SELECT 1 FROM stock_klines s
                          WHERE s.code = e.code AND s.date = e.date AND s.source = 'baostock')
        """).fetchone()[0]
        log.info(f"与 stock_klines(baostock) 重叠行: {overlap:,}")

        # 3. 逐批迁移
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("BEGIN")

        t_start = time.time()
        migrated = 0
        skipped = 0

        # 分批读取 etf_klines
        offset = 0
        while True:
            rows = conn.execute(
                "SELECT code, date, open, close, high, low, volume, amount "
                "FROM etf_klines ORDER BY code, date LIMIT ? OFFSET ?",
                (BATCH_COMMIT, offset),
            ).fetchall()

            if not rows:
                break

            for row in rows:
                code, dt, o, c, h, l, vol, amt = row

                # 检查 stock_klines 是否已有同花顺数据
                existing = conn.execute(
                    "SELECT 1 FROM stock_klines WHERE code=? AND date=? AND source='10jqka'",
                    (code, dt),
                ).fetchone()

                if existing:
                    skipped += 1
                    continue

                conn.execute(
                    """INSERT OR REPLACE INTO stock_klines
                       (code, date, open, high, low, close, volume, amount,
                        preclose, turnover_rate, pctChg, peTTM, pbMRQ, isST,
                        adjust_type, source)
                       VALUES (?,?,?,?,?,?,?,?,
                               NULL, NULL, NULL, NULL, NULL, NULL,
                               'qfq', '10jqka')""",
                    (code, dt, o, h, l, c, vol, amt),
                )
                migrated += 1

            offset += BATCH_COMMIT

            if offset % (BATCH_COMMIT * 10) == 0:
                conn.commit()
                conn.execute("BEGIN")
                elapsed = time.time() - t_start
                rate = offset / elapsed if elapsed > 0 else 0
                pct = offset / total_rows * 100
                eta = (total_rows - offset) / rate if rate > 0 else 0
                print(
                    f"\r进度: {offset:,}/{total_rows:,} ({pct:.1f}%) · "
                    f"迁移={migrated:,} 跳过={skipped:,} · "
                    f"{rate:.0f}行/秒 · ETA {eta:.0f}秒  ",
                    end="", flush=True
                )

        conn.commit()

        elapsed = time.time() - t_start
        print()

        # 4. 最终统计
        new_total = conn.execute("SELECT COUNT(*) FROM stock_klines").fetchone()[0]
        new_min = conn.execute("SELECT MIN(date) FROM stock_klines").fetchone()[0]
        new_max = conn.execute("SELECT MAX(date) FROM stock_klines").fetchone()[0]
        new_codes = conn.execute("SELECT COUNT(DISTINCT code) FROM stock_klines").fetchone()[0]

        log.info("=" * 60)
        log.info(f"迁移完成！耗时 {elapsed:.1f}秒")
        log.info(f"迁移={migrated:,} 跳过={skipped:,}")
        log.info(f"stock_klines: {new_codes}只, {new_min}~{new_max}, {new_total:,}行")

        # 5. 验证28只ETF的覆盖
        etfs = [
            "159338", "510500", "159845", "159915", "588000",
            "159928", "512690", "159996", "512800", "512070",
            "159622", "512170", "513060", "512480", "159732",
            "159819", "159611", "515030", "512400", "515220",
            "518880", "512890", "159869", "159227",
            "513100", "513500", "513260", "159792",
        ]
        print(f"\n{'代码':>8} {'最早':>12} {'最晚':>12} {'行数':>6} {'覆盖回测?':>10}")
        print("-" * 52)
        ok = 0
        for code in etfs:
            r = conn.execute(
                "SELECT MIN(date), MAX(date), COUNT(*) FROM stock_klines WHERE code=?",
                (code,),
            ).fetchone()
            mn, mx, cnt = r[0] or "N/A", r[1] or "N/A", r[2] or 0
            cov = "✅" if mn and mn <= "2021-01-04" and mx and mx >= "2026-07-15" else "❌"
            if cov == "✅":
                ok += 1
            print(f"{code:>8} {str(mn):>12} {str(mx):>12} {cnt:>6} {cov:>10}")
        print(f"\n覆盖回测区间(2021-01-04~2026-07-15): {ok}/{len(etfs)}")


if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="migrate-etf-klines.log")
    main()
