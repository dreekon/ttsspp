#!/usr/bin/env python3
"""临时补数：从 akshare 拉指定日期 ETF 日K线，幂等写入远程 StockDB daily_kline。
用法: python3 backfill_remote_0807.py <YYYYMMDD> [--codes 512980,512400]
仅补缺失日期，INSERT OR REPLACE 幂等。
"""
import sys, time, requests
import akshare as ak

STOCKDB_URL = 'http://10.10.10.10:8000'
TARGET = sys.argv[1] if len(sys.argv) > 1 else '20260807'

# 扫描池全部 57 只（S8 之外）
ALL = ['512480','512760','159995','159997','515260','159813',
       '515030','515790','516160','159755','159752',
       '159929','512170','159992','512290','159828',
       '159928','512690','515650','159766',
       '512880','512800','512070','159841','510230','159940',
       '512660','512670','512680',
       '512400','515220','159876','159880',
       '512980','159869','159805',
       '512200','159707',
       '515880','159994','159811',
       '513050','513180','513330','513060','513120','159920',
       '510880','515080','515180','159708',
       '510050','510180','159901','159919','159845','510500']

if '--codes' in sys.argv:
    i = sys.argv.index('--codes')
    ALL = sys.argv[i+1].split(',')

if '--retry-file' in sys.argv:
    i = sys.argv.index('--retry-file')
    with open(sys.argv[i+1]) as f:
        ALL = [l.strip() for l in f if l.strip() and not l.startswith('#')]

def remote_sql(sql, max_rows=100):
    r = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql, 'max_rows': max_rows}, timeout=60)
    d = r.json()
    if not d.get('ok'):
        raise RuntimeError(f"remote err: {d}")
    return d.get('rows') or []

def get_existing(code):
    rows = remote_sql(f"SELECT date, close, source FROM daily_kline WHERE code='{code}' AND date={TARGET}")
    return rows

def insert_row(code, name, o, h, l, c, vol, amount, pct, amp, turn, pre_close):
    sql = (f"INSERT OR REPLACE INTO daily_kline "
           f"(code, date, name, open, high, low, close, volume, amount, pct_chg, amplitude, turnover, pre_close, source) "
           f"VALUES ('{code}', {TARGET}, '{name}', {o}, {h}, {l}, {c}, {vol}, {amount}, {pct}, {amp}, {turn}, {pre_close}, 'akshare')")
    d = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql}, timeout=60).json()
    if not d.get('ok'):
        raise RuntimeError(f"insert fail {code}: {d}")

def main():
    d8 = TARGET
    d_dash = f"{d8[:4]}-{d8[4:6]}-{d8[6:]}"
    ok = empty = fail = skipped = 0
    for code in ALL:
        df = None
        for attempt in range(4):
            try:
                df = ak.fund_etf_hist_em(symbol=code, period='daily',
                                         start_date=d8, end_date=d8, adjust='')
                break
            except Exception as e:
                if attempt < 3:
                    time.sleep(8)
        if df is None:
            print(f"  {code}: FETCH_ERR (4次重试失败)")
            fail += 1
            continue
        if df is None or len(df) == 0:
            print(f"  {code}: 无数据")
            empty += 1
            continue
        r = df.iloc[-1]
        date_str = str(r['日期'])
        if date_str.replace('-', '') != d8:
            print(f"  {code}: 返回日期 {date_str} != {d8}，跳过")
            skipped += 1
            continue
        # 名称从 akshare 无 → 保留原库名称（查库）
        name = None
        try:
            ex = get_existing(code)
            if ex:
                name = ex[0][2]
        except Exception:
            pass
        name_sql = "NULL" if name is None else f"'{name}'"
        o, h, l, c = float(r['开盘']), float(r['最高']), float(r['最低']), float(r['收盘'])
        vol = float(r['成交量']) * 100  # akshare成交量单位=手, 库内统一为股
        amount = float(r['成交额'])
        pct = float(r['涨跌幅'])
        amp = float(r['振幅'])
        turn = float(r['换手率'])
        pre_close = round(c / (1 + pct/100), 4) if abs(pct) > 0 else c
        insert_row(code, name_sql, o, h, l, c, vol, amount, pct, amp, turn, pre_close)
        print(f"  {code}: OK {date_str} close={c}")
        ok += 1
        time.sleep(0.5)
    print(f"\n完成: ok={ok} empty={empty} fail={fail} skip={skipped} 共{len(ALL)}只")

if __name__ == '__main__':
    main()
