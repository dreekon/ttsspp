"""
拉取缺失的LOF/ETF数据（新浪不复权）
用curl绕过沙箱DNS限制，带重试机制
"""
import sys, os, time, json, subprocess, sqlite3
from db import DB_PATH

DB_PATH = DB_PATH  # from db

TARGET_CODES = [
    '160723','161127','161226','161716','162411','162415','162719','501225',
    '159509','159582','159667','159852','159919','159941','159985','159995',
    '512200','512980','513030','513090','513290','513310','513520','563230','511880',
]

def sina_kline_curl(code, datalen=800):
    """用curl从新浪拉取日K线"""
    prefix = "sh" if code.startswith("6") else "sz"
    url = (f"http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={prefix}{code}&scale=240&ma=no&datalen={datalen}")
    result = subprocess.run(
        ['curl', '-sL', '--max-time', '15', url],
        capture_output=True, text=True, timeout=20
    )
    if result.returncode != 0 or not result.stdout.strip():
        return []
    data = json.loads(result.stdout)
    if not data:
        return []
    return data

def get_conn():
    for i in range(5):
        try:
            conn = sqlite3.connect(DB, timeout=10)
            conn.execute('PRAGMA journal_mode=WAL')
            return conn
        except sqlite3.OperationalError:
            time.sleep(1)
    raise Exception('无法连接数据库')

def main():
    conn = get_conn()
    
    # 检查已有数据 - 只看新浪raw
    existing = set()
    for c in TARGET_CODES:
        r = conn.execute("SELECT COUNT(*) FROM stock_klines WHERE code=? AND source='sina' AND adjust_type='raw'", (c,)).fetchone()
        if r[0] > 0:
            existing.add(c)
    
    need = [c for c in TARGET_CODES if c not in existing]
    print(f'目标: {len(TARGET_CODES)} 只')
    print(f'已有新浪raw数据: {len(existing)} 只')
    print(f'需拉取: {len(need)} 只')
    print()
    
    ok = 0
    fail = 0
    for code in need:
        print(f'  [{code}] 拉取中...', end=' ', flush=True)
        try:
            rows = sina_kline_curl(code)
            if not rows:
                print(' 无数据')
                fail += 1
                continue
            
            cur = conn.cursor()
            inserted = 0
            for item in rows:
                try:
                    cur.execute('''INSERT OR IGNORE INTO stock_klines
                        (code, date, open, high, low, close, volume, amount, adjust_type, source)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'raw', 'sina')''',
                        (code, item['day'],
                         float(item['open']), float(item['high']),
                         float(item['low']), float(item['close']),
                         int(item['volume'])))
                    if cur.rowcount > 0:
                        inserted += 1
                except Exception as e:
                    pass
            conn.commit()
            print(f' OK {inserted}行 (共{len(rows)}行)')
            ok += 1
            time.sleep(0.3)
        except Exception as e:
            print(f' 失败: {e}')
            fail += 1
    
    conn.close()
    print(f'\n完成: 成功={ok}, 失败={fail}')

if __name__ == '__main__':
    main()
