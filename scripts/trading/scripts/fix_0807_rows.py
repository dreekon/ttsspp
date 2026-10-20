#!/usr/bin/env python3
"""修复 08-07 补数行：
1) source='akshare' 的行 volume ×100（手→股，与库一致）
2) 所有 08-07 行的 name 从 08-06 行回填
幂等（INSERT OR REPLACE）。
"""
import sys, requests

STOCKDB_URL = 'http://10.10.10.10:8000'
TARGET = '20260807'
PREV = '20260806'

def remote_sql(sql, max_rows=20000):
    r = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql, 'max_rows': max_rows}, timeout=120)
    d = r.json()
    if not d.get('ok'):
        raise RuntimeError(f"remote err: {d}")
    return d.get('rows') or []

def main():
    # 1. 取 08-06 行 name 映射
    rows_prev = remote_sql(f"SELECT code, name FROM daily_kline WHERE date={PREV}")
    name_map = {r[0]: r[1] for r in rows_prev}
    print(f"08-06 行: {len(name_map)} 只")

    # 2. 取 08-07 全部行
    rows_t = remote_sql(f"SELECT code, open, high, low, close, volume, amount, pct_chg, amplitude, turnover, pre_close, source FROM daily_kline WHERE date={TARGET}")
    print(f"08-07 行: {len(rows_t)} 只")

    fixed_vol = fixed_name = 0
    for r in rows_t:
        code, o, h, l, c, vol, amount, pct, amp, turn, pre_close, source = r
        # 注意: volume 单位已在首次修复时统一(手→股), 此处不再换算(保持幂等)。
        # 若未来重新补数, backfill 脚本需直接写入"股"单位(akshare成交量×100, 新浪已是股)。
        # name 回填
        name = name_map.get(code)
        name_sql = "NULL" if name is None else f"'{name}'"
        fixed_name += 1
        sql = (f"INSERT OR REPLACE INTO daily_kline "
               f"(code, date, name, open, high, low, close, volume, amount, pct_chg, amplitude, turnover, pre_close, source) "
               f"VALUES ('{code}', {TARGET}, {name_sql}, {o}, {h}, {l}, {c}, {vol}, "
               f"{'NULL' if amount is None else amount}, {'NULL' if pct is None else pct}, "
               f"{'NULL' if amp is None else amp}, {'NULL' if turn is None else turn}, "
               f"{'NULL' if pre_close is None else pre_close}, '{source}')")
        d = requests.post(f'{STOCKDB_URL}/api/sql', json={'sql': sql}, timeout=60).json()
        if not d.get('ok'):
            raise RuntimeError(f"fix fail {code}: {d}")
    print(f"完成: volume修正={fixed_vol} name回填={fixed_name}")

if __name__ == '__main__':
    main()
