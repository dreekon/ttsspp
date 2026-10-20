#!/usr/bin/env python3
"""每日两融数据采集（上海+深圳）→ LGDB 每日两融

数据源: akshare macro_china_market_margin_sh / macro_china_market_margin_sz
调度: 每个交易日 18:10 由 hermes cron 触发
"""

import logging
import os
import sys
from datetime import datetime, timedelta

import akshare as ak

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import setup_logging
from lgdb_client import LgdbClient
from lgdb_writer import latest_first_key, lgdb_keys, lgdb_len, spec_for, write_rows

LOG_DIR = os.path.expanduser("~/doc/audit")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "daily-margin.log")

log = logging.getLogger(__name__)


def fetch_margin():
    """获取两市最新融资融券余额"""
    # 上海（含日期）
    df_sh = ak.macro_china_market_margin_sh()
    df_sz = ak.macro_china_market_margin_sz()

    # 取最新一条
    sh_latest = df_sh.iloc[-1]
    sz_latest = df_sz.iloc[-1]

    date = str(sh_latest["日期"])
    sh_total = float(sh_latest["融资融券余额"])
    sz_total = float(sz_latest["融资融券余额"])

    return {
        "date": date,
        "sh_balance": sh_total,
        "sz_balance": sz_total,
        "total_balance": sh_total + sz_total,
    }


def backfill_missing(client, dry_run=False):
    """补回7/9至今 Lgdb 缺失数据"""
    latest = latest_first_key(client, "每日两融")
    if latest is None:
        latest = "2026-07-01"

    df_sh = ak.macro_china_market_margin_sh()
    df_sz = ak.macro_china_market_margin_sz()

    # 合并：上海为主，日期对齐
    merged = df_sh[["日期", "融资融券余额"]].copy()
    merged.columns = ["date", "sh_balance"]

    # 深圳行数不同，按日期对齐
    sz_map = dict(zip(df_sz["日期"], df_sz["融资融券余额"]))
    merged["sz_balance"] = merged["date"].map(sz_map)
    # 若有深圳缺行的，用前值填充
    merged["sz_balance"] = merged["sz_balance"].ffill()
    merged["total_balance"] = merged["sh_balance"] + merged["sz_balance"]

    # 过滤出最新日期之后的
    merged["date"] = merged["date"].astype(str)
    new_rows = merged[merged["date"] > latest]
    if len(new_rows) == 0:
        log.info(f"无需补回，最新已是 {latest}")
        return 0

    log.info(f"补回 {len(new_rows)} 天数据（{latest} → {new_rows.iloc[-1]['date']}）")

    rows = []
    for _, r in new_rows.iterrows():
        rows.append({
            "date": str(r["date"]),
            "sh_balance": float(r["sh_balance"]),
            "sz_balance": float(r["sz_balance"]),
            "total_balance": float(r["total_balance"]),
        })
    write_rows(client, spec_for("daily_margin"), rows, dry_run=dry_run)

    return len(new_rows)


def main(dry_run=False):
    today = datetime.now()
    today_str = today.strftime("%Y-%m-%d")

    log.info("=" * 60)
    log.info(f"两融数据采集启动 · {today_str}")
    log.info(f"日志: {LOG_PATH}")

    with LgdbClient() as client:
        # 先补回
        try:
            n = backfill_missing(client, dry_run=dry_run)
            log.info(f"补回完成: {n} 天")
        except Exception as e:
            log.error(f"补回失败: {e}")

        # 再采集当天
        try:
            data = fetch_margin()
        except Exception as e:
            log.error(f"采集最新数据失败: {e}")
            sys.exit(1)

        log.info(f"上海融资融券余额: {data['sh_balance']/1e8:.2f}亿")
        log.info(f"深圳融资融券余额: {data['sz_balance']/1e8:.2f}亿")
        log.info(f"两市合计: {data['total_balance']/1e8:.2f}亿")

        write_rows(
            client,
            spec_for("daily_margin"),
            [data],
            dry_run=dry_run,
        )

        d = latest_first_key(client, "每日两融")
        c = lgdb_len(client, "每日两融")
        state = "DRY-RUN" if dry_run else "写入成功"
        log.info(f"{state} · 最新日期={d} · 总行数={c}")

        # 验证（从 LGDB key/get 回读）
        dates = [
            path.split(":", 1)[1]
            for path in lgdb_keys(client, "每日两融")
            if isinstance(path, str) and ":" in path
        ]
        for date_key in sorted(dates)[-5:]:
            row = client.get("每日两融", date_key)
            if row:
                total = row.get('total_balance') or 0
                log.info(f"  验证: {row.get('date')} 两市余额={total/1e8:.2f}亿")

    log.info("=" * 60)
    log.info("完成")


if __name__ == "__main__":
    import argparse
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="daily-margin.log")
    parser = argparse.ArgumentParser(description="两融采集写到 LGDB")
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印，不写 LGDB")
    args = parser.parse_args()
    main(dry_run=args.dry_run)
