#!/usr/bin/env python3
"""
5分钟K线历史回填脚本
数据源：Baostock（主）+ 新浪（补缺）
写入：minute_klines_v2 表（frequency='15'）

用法：
  python3 backfill_minute_klines.py           # 回填全部S8 ETF
  python3 backfill_minute_klines.py 159915    # 回填单只
  python3 backfill_minute_klines.py --recent  # 只回填最近30天
"""
import sys, os, time, json, urllib.request
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqlite3
from datetime import datetime, timedelta

# ---------- DB ----------
DB_PATH = os.path.expanduser('~/projects/data/trading_data.db')
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    return conn

# ---------- ETF池（S8 16只） ----------
S8_ETFS = [
    ('159915', '创业板ETF易方达', 'sz'),
    ('159985', '豆粕ETF华夏', 'sz'),
    ('160723', '嘉实原油LOF', 'sz'),
    ('161716', '招商双债LOF', 'sh'),
    ('162719', '石油LOF华宝', 'sz'),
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

# Baostock已知无数据的ETF（用新浪）
BAOSTOCK_NO_DATA = {'161716', '513290', '518880'}
# Baostock数据太少的ETF（也用新浪补）
BAOSTOCK_SHORT = {'501225'}

# ---------- Baostock采集 ----------
def fetch_baostock(code, exchange, start_date='2018-01-01', end_date=None):
    """从Baostock拉5分钟K线"""
    if code in BAOSTOCK_NO_DATA:
        return []
    end_date = end_date or datetime.now().strftime('%Y-%m-%d')
    bs_code = f"{exchange}.{code}"
    
    import baostock as bs
    lg = bs.login()
    if lg.error_code != '0':
        print(f'  Baostock登录失败: {lg.error_msg}')
        return []
    
    try:
        rs = bs.query_history_k_data_plus(
            bs_code,
            'date,time,open,high,low,close,volume,amount',
            start_date=start_date,
            end_date=end_date,
            frequency='15',
            adjustflag='1'
        )
        if rs.error_code != '0':
            if rs.error_code == '10004005':  # 无数据
                BAOSTOCK_NO_DATA.add(code)
                return []
            print(f'  Baostock查询失败({code}): {rs.error_msg}')
            return []
        
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        
        if len(rows) < 48:  # 不足1天数据
            BAOSTOCK_NO_DATA.add(code)
            return []
        
        return rows
    finally:
        bs.logout()

# ---------- 新浪采集 ----------
def fetch_sina(code, exchange, datalen=2000):
    """从新浪拉15分钟K线"""
    url = (f'https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
           f'CN_MarketData.getKLineData?symbol={exchange}{code}&scale=15&ma=no&datalen={datalen}')
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('gbk'))
        return data
    except Exception as e:
        print(f'  新浪请求失败({code}): {e}')
        return []

# ---------- 写入DB ----------
def upsert_rows(conn, rows, code, frequency='15', source='baostock'):
    """批量写入，忽略已存在"""
    inserted = 0
    skipped = 0
    cur = conn.cursor()
    for row in rows:
        if source == 'baostock':
            # baostock格式: [date, time, open, high, low, close, volume, amount]
            date_str = row[0]
            time_str = row[1][8:]  # '20260105094500000' → '094500000'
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
            # sina格式: {'day': '2026-07-21 14:50:00', 'open': '3.707', ...}
            day_time = row['day']  # '2026-07-21 14:50:00'
            date_str = day_time[:10]
            time_str = day_time[11:19]
            try:
                open_v = float(row['open']) if row.get('open') else None
                high_v = float(row['high']) if row.get('high') else None
                low_v = float(row['low']) if row.get('low') else None
                close_v = float(row['close']) if row.get('close') else None
                volume_v = float(row.get('volume', 0)) if row.get('volume') else 0
                amount_v = 0  # sina返回的5分钟K线没有amount字段
            except (ValueError, KeyError):
                continue
        
        if close_v is None:
            continue
        
        try:
            cur.execute('''
                INSERT OR IGNORE INTO minute_klines_v2
                (code, date, time, open, high, low, close, volume, amount, frequency, source, adjust_type)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'raw')
            ''', (code, date_str, time_str, open_v, high_v, low_v, close_v, volume_v, amount_v, frequency, source))
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
        except Exception as e:
            print(f'  写入失败({code} {date_str} {time_str}): {e}')
    
    conn.commit()
    return inserted, skipped

# ---------- 单只ETF回填 ----------
def backfill_one(code, exchange, name, recent_only=False):
    """回填单只ETF的5分钟K线"""
    print(f'\n{"="*50}')
    print(f'{code} {name} ({exchange})')
    print(f'{"="*50}')
    
    conn = get_conn()
    
    # 检查已有数据
    start = '2026-07-01' if recent_only else '2018-01-01'
    end = datetime.now().strftime('%Y-%m-%d')
    
    # Baostock
    baostock_rows = fetch_baostock(code, exchange, start, end)
    if baostock_rows:
        print(f'  Baostock: {len(baostock_rows)}条')
        ins, skp = upsert_rows(conn, baostock_rows, code, source='baostock')
        print(f'    写入{ins}条, 跳过{skp}条')
    
    # 检查是否需要新浪补缺
    cur = conn.execute(
        'SELECT COUNT(*) FROM minute_klines_v2 WHERE code=? AND frequency=?',
        (code, '15')
    )
    total = cur.fetchone()[0]
    
    # 检查最新数据日期
    cur = conn.execute(
        'SELECT MAX(date) FROM minute_klines_v2 WHERE code=? AND frequency=?',
        (code, '15')
    )
    max_date = cur.fetchone()[0]
    today = datetime.now().strftime('%Y-%m-%d')
    needs_supplement = total < 16 or code in BAOSTOCK_SHORT or (max_date and max_date < '2026-07-15')
    
    if needs_supplement:
        print(f'  DB已存{total}条(最新{max_date}), 需新浪补缺...')
        sina_rows = fetch_sina(code, exchange)
        if sina_rows:
            print(f'  新浪: {len(sina_rows)}条')
            existing_dates = set()
            for r in conn.execute(
                'SELECT DISTINCT date FROM minute_klines_v2 WHERE code=? AND frequency=?',
                (code, '15')
            ):
                existing_dates.add(r[0])
            
            new_rows = [r for r in sina_rows if r['day'][:10] not in existing_dates]
            print(f'    其中{len(new_rows)}条是新日期')
            if new_rows:
                ins, skp = upsert_rows(conn, new_rows, code, source='sina')
                print(f'    写入{ins}条, 跳过{skp}条')
    
    # 最终统计
    cur = conn.execute(
        'SELECT MIN(date), MAX(date), COUNT(*) FROM minute_klines_v2 WHERE code=? AND frequency=?',
        (code, '15')
    )
    min_d, max_d, cnt = cur.fetchone()
    print(f'  最终: {cnt}条, {min_d} ~ {max_d}')
    conn.close()

# ---------- 主入口 ----------
def main():
    recent_only = '--recent' in sys.argv
    
    # 过滤指定标的
    targets = [a for a in sys.argv[1:] if not a.startswith('--')]
    
    etfs = [(c, e, n) for c, n, e in S8_ETFS]
    if targets:
        etfs = [(c, e, n) for c, n, e in S8_ETFS if c in targets or n in targets]
        if not etfs:
            print(f'未找到标的: {targets}')
            sys.exit(1)
    
    for code, exchange, name in etfs:
        t0 = time.time()
        backfill_one(code, exchange, name, recent_only)
        elapsed = time.time() - t0
        print(f'  耗时: {elapsed:.1f}s')
        time.sleep(1)  # 限速

if __name__ == '__main__':
    main()
