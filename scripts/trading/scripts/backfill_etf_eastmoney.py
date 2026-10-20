#!/usr/bin/env python3
"""
ETF历史数据重拉脚本 - 从东方财富(akshare)拉取28只ETF的不复权数据，写入etf_klines。
幂等（INSERT OR REPLACE），防拉黑（串行+随机sleep+重试）。
"""

import sqlite3
import time
import random
import sys
import traceback

import akshare as ak

DB_PATH = "/Users/admin/projects/data/trading_data.db"

# 28只ETF (按任务分类)
ETF_CODES = [
    # 宽基5
    "159338", "510500", "159845", "159915", "588000",
    # 消费3
    "159928", "512690", "159996",
    # 金融2
    "512800", "512070",
    # 军工1
    "159865",
    # 医药2
    "159766", "159870",
    # 科技5
    "516970", "512480", "159995", "512760", "159813",
    # 新能源3
    "159852", "159869", "515030",
    # 周期2
    "159847", "159992",
    # 创新药2
    "159622", "516010",
    # 跨境/商品/债券3
    "513100", "518880", "159985",
]

START_DATE = "20000101"
END_DATE = "20260720"

ADJUST_TYPE = "raw"
SOURCE = "eastmoney"

RETRY_COUNT = 3
RETRY_DELAY = 5  # seconds
SLEEP_BETWEEN_ETFS_MIN = 3
SLEEP_BETWEEN_ETFS_MAX = 5
JITTER_MIN = 0.5
JITTER_MAX = 1.5


def fetch_etf_data(code):
    """从东方财富拉取ETF不复权数据，带重试"""
    for attempt in range(1, RETRY_COUNT + 1):
        try:
            # 每次请求前加jitter
            jitter = random.uniform(JITTER_MIN, JITTER_MAX)
            time.sleep(jitter)

            df = ak.fund_etf_hist_em(
                symbol=code,
                period="daily",
                start_date=START_DATE,
                end_date=END_DATE,
                adjust="",
            )

            if df is None or df.empty:
                print(f"  ⚠ {code}: 返回空数据")
                return None

            return df

        except Exception as e:
            print(f"  ⚠ {code}: 第{attempt}次请求失败: {e}")
            if attempt < RETRY_COUNT:
                print(f"    等待{RETRY_DELAY}秒后重试...")
                time.sleep(RETRY_DELAY)
            else:
                print(f"  ✗ {code}: 重试{RETRY_COUNT}次后仍失败，跳过")
                return None


def process_etf_data(code, df):
    """处理DataFrame并写入数据库"""
    rows = []
    for _, row in df.iterrows():
        date_val = str(row["日期"])
        open_val = float(row["开盘"])
        high_val = float(row["最高"])
        low_val = float(row["最低"])
        close_val = float(row["收盘"])
        # 成交量单位是"手"，×100转为股
        volume_val = int(row["成交量"]) * 100
        # 成交额单位是元，直接存
        amount_val = float(row["成交额"])

        rows.append((
            code, date_val, open_val, close_val, high_val, low_val,
            volume_val, amount_val
        ))

    return rows


def write_to_db(cursor, rows):
    """批量写入数据库（幂等）"""
    cursor.executemany(
        "INSERT OR REPLACE INTO etf_klines (code, date, open, close, high, low, volume, amount) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        rows
    )


def main():
    print("=" * 70)
    print(f"ETF历史数据重拉脚本 - 东财不复权")
    print(f"日期范围: {START_DATE} ~ {END_DATE}")
    print(f"ETF数量: {len(ETF_CODES)}")
    print(f"调整类型: {ADJUST_TYPE} (不复权)")
    print(f"数据源: {SOURCE}")
    print(f"数据库: {DB_PATH}")
    print("=" * 70)

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()

    total_inserted = 0
    failed_codes = []

    for i, code in enumerate(ETF_CODES, 1):
        print(f"\n[{i}/{len(ETF_CODES)}] 处理 {code} ...")

        # ETF之间sleep 3~5秒随机 (除了第一只)
        if i > 1:
            sleep_time = random.uniform(SLEEP_BETWEEN_ETFS_MIN, SLEEP_BETWEEN_ETFS_MAX)
            print(f"  等待 {sleep_time:.1f} 秒...")
            time.sleep(sleep_time)

        # 拉取数据
        df = fetch_etf_data(code)
        if df is None:
            failed_codes.append(code)
            continue

        # 处理数据
        rows = process_etf_data(code, df)
        if not rows:
            print(f"  ⚠ {code}: 处理后无有效数据")
            continue

        # 写入数据库
        write_to_db(cursor, rows)
        conn.commit()

        date_min = rows[0][1]
        date_max = rows[-1][1]
        total_inserted += len(rows)

        print(f"  ✓ 写入 {len(rows)} 行, 日期范围: {date_min} ~ {date_max}")

    conn.close()

    print("\n" + "=" * 70)
    print(f"完成!")
    print(f"  写入新数据总计: {total_inserted} 行")
    if failed_codes:
        print(f"  失败ETF ({len(failed_codes)}): {', '.join(failed_codes)}")
    else:
        print(f"  全部成功!")
    print("=" * 70)


if __name__ == "__main__":
    main()
