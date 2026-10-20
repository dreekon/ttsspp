#!/usr/bin/env python3
"""临时补数v2：从新浪拉指定日期ETF日K线，写入远程 StockDB daily_kline。
用法: python3 backfill_remote_0807_sina.py <YYYYMMDD> --retry-file <file>
新浪接口: money.finance.sina.com.cn CN_MarketData.getKLineData (datalen 大, 取最后几天)
"""
import sys, time, json, requests, urllib.request

STOCKDB_URL = 'http://10.10.10.10:8000'
TARGET = sys.argv[1] if len(sys.argv) > 1 else '20260807'
T_DASH = f"{TARGET[:4]}-{TARGET[4:6]}-{TARGET[6:]}"

ALL = []
if '--retry-file' in sys.argv:
    i = sys.argv.index('--retry-file')
    with open(sys.argv[i+1]) as f:
        ALL = [l.strip() for l in f if l.strip() and not l.startswith('#')]

SINA_URL = ("http://money.finance.sina.com.cn/quotes_service/"
            "api/json_v2.php/CN_MarketData.getKLineData")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/120.0.0.0 Safari/537.36"}

def sina_prefix(code):
    return "sh" if code.startswith(("5", "6")) else "sz"

def fetch_kline(code):
    url = f"{SINA_URL}?symbol={sina_prefix(code)}{code}&scale=240&ma=no&datalen=300"
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        text = resp.read().decode("utf-8", errors="replace")
    return json.loads(text)

def remote_sql(sql, max_rows=100):
    r = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql, 'max_rows': max_rows}, timeout=60)
    d = r.json()
    if not d.get('ok'):
        raise RuntimeError(f"remote err: {d}")
    return d.get('rows') or []

def insert_row(code, o, h, l, c, vol, pct, amp, pre_close):
    sql = (f"INSERT OR REPLACE INTO daily_kline "
           f"(code, date, name, open, high, low, close, volume, amount, pct_chg, amplitude, turnover, pre_close, source) "
           f"VALUES ('{code}', {TARGET}, NULL, {o}, {h}, {l}, {c}, {vol}, NULL, {pct}, {amp}, NULL, {pre_close}, 'sina')")
    d = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql}, timeout=60).json()
    if not d.get('ok'):
        raise RuntimeError(f"insert fail {code}: {d}")

def main():
    ok = fail = 0
    for code in ALL:
        data = None
        for attempt in range(3):
            try:
                data = fetch_kline(code)
                break
            except Exception as e:
                if attempt < 2:
                    time.sleep(4)
        if not data:
            print(f"  {code}: SINA_ERR")
            fail += 1
            continue
        row = None
        for item in data:
            if item.get('day') == T_DASH:
                row = item
                break
        if row is None:
            print(f"  {code}: 无{T_DASH}数据(最新{data[-1].get('day') if data else '?'})")
            fail += 1
            continue
        o = float(row['open']); h = float(row['high']); l = float(row['low'])
        c = float(row['close']); vol = float(row['volume'])
        pct = round((c / o - 1) * 100, 2)
        amp = round((h - l) / o * 100, 2)
        pre_close = round(c / (1 + pct/100), 4) if abs(pct) > 0.0001 else c
        try:
            insert_row(code, o, h, l, c, vol, pct, amp, pre_close)
            print(f"  {code}: OK {T_DASH} close={c}")
            ok += 1
        except Exception as e:
            print(f"  {code}: INS_ERR {str(e)[:80]}")
            fail += 1
        time.sleep(1.2)
    print(f"\n完成: ok={ok} fail={fail} 共{len(ALL)}只")

if __name__ == '__main__':
    main()
