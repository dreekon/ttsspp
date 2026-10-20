#!/usr/bin/env python3
"""
akshare 每日情绪+游资数据采集
- 涨停/跌停/炸板家数
- 龙虎榜
- 强势股池

运行时机：每日15:35（收盘后）
写入表：每日情绪, 每日龙虎榜（LGDB）
"""
import logging
import os
import sys
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import setup_logging
from lgdb_client import LgdbClient
from lgdb_writer import spec_for, write_rows

LOG_DIR = os.path.expanduser("~/doc/audit")
log = logging.getLogger(__name__)


def collect_sentiment(date_str):
    import akshare as ak
    result = {'date': date_str}
    try:
        result['limit_up_count'] = len(ak.stock_zt_pool_em(date=date_str))
    except Exception:
        log.exception('collect_sentiment: limit_up_count failed')
        result['limit_up_count'] = None
    time.sleep(0.3)
    try:
        result['limit_down_count'] = len(ak.stock_zt_pool_dtgc_em(date=date_str))
    except Exception:
        log.exception('collect_sentiment: limit_down_count failed')
        result['limit_down_count'] = None
    time.sleep(0.3)
    try:
        result['broken_up_count'] = len(ak.stock_zt_pool_zbgc_em(date=date_str))
    except Exception:
        log.exception('collect_sentiment: broken_up_count failed')
        result['broken_up_count'] = None
    time.sleep(0.3)
    try:
        result['strong_count'] = len(ak.stock_zt_pool_strong_em(date=date_str))
    except Exception:
        log.exception('collect_sentiment: strong_count failed')
        result['strong_count'] = None
    time.sleep(0.3)
    try:
        df = ak.stock_market_activity_legu()
        result['activity_score'] = df.to_json(orient='records', force_ascii=False)
    except Exception:
        log.exception('collect_sentiment: activity_score failed')
        result['activity_score'] = None
    return result


def collect_lhb(date_str):
    import akshare as ak
    # 当天数据未就绪时回退 T-1（15:35 cron 跑时 akshare 当日数据常未更新）
    for attempt_date in (date_str, (datetime.strptime(date_str, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")):
        rows = []
        try:
            df = ak.stock_lhb_detail_em(start_date=attempt_date, end_date=attempt_date)
            if df is None:
                log.info("LHB %s 未就绪(None): %s, 跳过", date_str, attempt_date)
                continue
            if len(df) == 0:
                log.info("LHB %s 无数据: %s 采 0 条", date_str, attempt_date)
                continue
            for _, r in df.iterrows():
                rows.append({
                    'date': attempt_date,
                    'code': str(r.get('代码', '')),
                    'name': str(r.get('名称', '')),
                    'reason': str(r.get('上榜原因', ''))[:80],
                    'close': float(r.get('收盘价', 0) or 0),
                    'chg_pct': float(r.get('涨跌幅', 0) or 0),
                    'net_buy': float(r.get('龙虎榜净买额', 0) or 0),
                })
            if rows:
                return rows
        except Exception as e:
            # NoneType 非 subscriptable 是 akshare 对未就绪日期的典型表现, INFO 级别即可
            err_msg = str(e)
            if "NoneType" in err_msg or "not subscriptable" in err_msg:
                log.info("LHB %s 未就绪: %s", attempt_date, err_msg)
            else:
                log.warning("LHB err (%s): %s", attempt_date, err_msg)
    return []


def save_all(date_str, dry_run=False):
    with LgdbClient() as client:
        # sentiment
        s = collect_sentiment(date_str)
        write_rows(client, spec_for("daily_sentiment"), [s], dry_run=dry_run)
        log.info(
            "情绪: 涨停%s 跌停%s 炸板%s 强势%s",
            s.get('limit_up_count'), s.get('limit_down_count'),
            s.get('broken_up_count'), s.get('strong_count'),
        )
        # lhb
        lhb_rows = collect_lhb(date_str)
        write_rows(client, spec_for("daily_lhb"), lhb_rows, dry_run=dry_run)
        log.info("龙虎榜: %d 条", len(lhb_rows))


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="akshare 情绪/龙虎榜采集写到 LGDB")
    parser.add_argument("date", nargs="?", default=None, help="日期 YYYYMMDD")
    parser.add_argument("--dry-run", action="store_true", help="只采集并打印，不写 LGDB")
    args = parser.parse_args(argv)

    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="akshare_collect.log")
    date_str = args.date or datetime.now().strftime("%Y%m%d")
    print(f"采集日期: {date_str}")
    save_all(date_str, dry_run=args.dry_run)
    print("Done")


if __name__ == "__main__":
    main(sys.argv[1:])
