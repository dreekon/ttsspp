#!/usr/bin/env python3
"""
5分钟K线每日增量采集（收盘后运行）
数据源：Baostock（主）+ 新浪（补缺）

定时：15:15每个交易日（收盘后）
"""
import sys, os, time, json, logging, urllib.request
import baostock as bs
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqlite3
from datetime import datetime, timedelta

from config import setup_logging
from db import DB_PATH

# S8 ETF池（16只，含无分钟数据的，留空处理）
S8_ETFS = [
    ('159915', '创业板ETF易方达', 'sz'),
    ('159985', '豆粕ETF华夏', 'sz'),
    ('160723', '嘉实原油LOF', 'sz'),
    ('161716', '招商双债LOF', 'sz'),
    ('501225', '全球芯片LOF', 'sh'),
    ('510300', '沪深300ETF', 'sh'),
    ('511880', '银华日利ETF', 'sh'),
    ('512890', '红利低波ETF', 'sh'),
    ('513030', '德国ETF', 'sh'),
    ('513100', '纳指ETF国泰', 'sh'),
    ('513290', '纳指生物科技ETF', 'sz'),
    ('513310', '中韩半导体ETF', 'sh'),
    ('513520', '日经ETF', 'sh'),
    ('518880', '黄金ETF', 'sz'),
    ('588000', '科创50ETF', 'sh'),
]

# Baostock已知无15分钟数据的ETF
BAOSTOCK_NO_DATA = {'161716', '513290', '518880'}

# 行业指数池（新浪5分钟，来自 etf_index_map）
# 格式: (sina_code, index_name)
log = logging.getLogger(__name__)


def get_index_pool(conn):
    rows = conn.execute("""
        SELECT DISTINCT eim.sina_code, eim.index_name
        FROM etf_index_map eim
        WHERE eim.data_available=1 AND eim.sina_code IS NOT NULL AND eim.sina_code != ''
        ORDER BY eim.sina_code
    """).fetchall()
    return [(r[0], r[1]) for r in rows]

def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    return conn

def upsert_rows(conn, rows, code, source='baostock'):
    """批量写入，跳过已存在"""
    inserted = 0
    cur = conn.cursor()
    for row in rows:
        if source == 'baostock':
            date_str = row[0]
            time_str = row[1][8:]
            time_str = f'{time_str[:2]}:{time_str[2:4]}:00'
            try:
                open_v = float(row[2]) if row[2] else None
                high_v = float(row[3]) if row[3] else None
                low_v = float(row[4]) if row[4] else None
                close_v = float(row[5]) if row[5] else None
                volume_v = float(row[6]) if row[6] else None
                amount_v = float(row[7]) if row[7] else None
            except (ValueError, IndexError):
                continue
        else:
            day_time = row['day']
            date_str = day_time[:10]
            time_str = day_time[11:19]
            try:
                open_v = float(row['open']) if row.get('open') else None
                high_v = float(row['high']) if row.get('high') else None
                low_v = float(row['low']) if row.get('low') else None
                close_v = float(row['close']) if row.get('close') else None
                volume_v = float(row.get('volume', 0)) or 0
                amount_v = 0
            except (ValueError, KeyError):
                continue
        
        if close_v is None:
            continue
        
        try:
            cur.execute('''
                INSERT OR IGNORE INTO minute_klines_v2
                (code, date, time, open, high, low, close, volume, amount, frequency, source, adjust_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '15', ?, 'raw')
            ''', (code, date_str, time_str, open_v, high_v, low_v, close_v, volume_v, amount_v, source))
            if cur.rowcount > 0:
                inserted += 1
        except Exception:
            continue
    conn.commit()
    return inserted

def fetch_baostock_today(code, exchange):
    """拉今天Baostock 5分钟数据（需已登录）"""
    if code in BAOSTOCK_NO_DATA:
        return []
    today = datetime.now().strftime('%Y-%m-%d')
    try:
        rs = bs.query_history_k_data_plus(
            f'{exchange}.{code}',
            'date,time,open,high,low,close,volume,amount',
            start_date=today,
            end_date=today,
            frequency='15',
            adjustflag='1'
        )
        if rs.error_code != '0':
            return []
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        return rows
    except Exception:
        return []

def fetch_sina_today(code, exchange):
    """拉今天新浪15分钟数据"""
    today = datetime.now().strftime('%Y-%m-%d')
    url = (f'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           f'CN_MarketData.getKLineData?symbol={exchange}{code}&scale=15&ma=no&datalen=200')
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('gbk'))
        return [r for r in data if r['day'][:10] == today]
    except Exception:
        return []

def collect_today():
    """采集今日15分钟数据"""
    today_str = datetime.now().strftime('%Y-%m-%d')
    log.info('=' * 60)
    log.info(f'15分钟K线增量采集开始 · {today_str}')
    
    conn = get_conn()
    total_inserted = 0
    
    # 批量登录Baostock（一次登录，全部查询）
    lg = bs.login()
    if lg.error_code != '0':
        log.error(f'Baostock登录失败: {lg.error_msg}')
        conn.close()
        return
    log.info(f'Baostock登录成功 · 采集 {len(S8_ETFS)} 只ETF')
    
    for code, name, exchange in S8_ETFS:
        # 检查今日是否已有足够数据（最后一条K线时间 >= 14:45 表示收盘数据完整）
        cur = conn.execute(
            'SELECT MAX(time) FROM minute_klines_v2 WHERE code=? AND date=? AND frequency=?',
            (code, today_str, '15')
        )
        latest_time = cur.fetchone()[0]
        if latest_time and latest_time >= '14:45:00':
            total_inserted += 1
            continue  # 今天数据已全
        
        # Baostock
        baostock_rows = fetch_baostock_today(code, exchange)
        if baostock_rows:
            today_bs = [r for r in baostock_rows if r[0] == today_str]
            if today_bs:
                ins = upsert_rows(conn, today_bs, code, source='baostock')
                total_inserted += ins
        
        # 检查是否需要新浪补（如果还没有14:45的数据，说明数据不全）
        cur = conn.execute(
            'SELECT MAX(time) FROM minute_klines_v2 WHERE code=? AND date=? AND frequency=?',
            (code, today_str, '15')
        )
        latest_after_bs = cur.fetchone()[0]
        if not latest_after_bs or latest_after_bs < '14:45:00':
            sina_rows = fetch_sina_today(code, exchange)
            if sina_rows:
                ins = upsert_rows(conn, sina_rows, code, source='sina')
                total_inserted += ins
        
        cur = conn.execute(
            'SELECT COUNT(*) FROM minute_klines_v2 WHERE code=? AND date=? AND frequency=?',
            (code, today_str, '15')
        )
        final = cur.fetchone()[0]
        if final == 0:
            log.warning(f'  {code}: 今日无15分钟数据（可能休市或数据源异常）')
    
    bs.logout()
    log.info(f'ETF: {total_inserted} 条 | 完成')

    # ── 2. 行业指数（新浪，15分钟）──
    index_pool = get_index_pool(conn)
    if index_pool:
        log.info(f'行业指数: {len(index_pool)} 个')
        idx_total = 0
        for sina_code, index_name in index_pool:
            # sina_code 格式: sh000993 / sz399971
            prefix = 'sh' if sina_code.startswith('sh') else 'sz'
            raw_code = sina_code[2:]  # 去掉 sh/sz 前缀
            bars = fetch_sina_today(raw_code, prefix)
            if not bars:
                continue
            ins = upsert_rows(conn, bars, sina_code, source='sina_index')
            idx_total += ins
        log.info(f'指数: {idx_total} 条')
        total_inserted += idx_total

    conn.close()
    log.info(f'合计: {total_inserted} 条 | 完成')

if __name__ == '__main__':
    setup_logging(level=logging.INFO, log_dir=os.path.expanduser('~/doc/audit'), log_name='minute-kline-incremental.log')
    collect_today()
