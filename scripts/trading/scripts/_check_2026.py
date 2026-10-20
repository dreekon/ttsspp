#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""分析2026年28只ETF走势 + M3信号"""
import sqlite3, os
from db import DB_PATH

db = DB_PATH  # from db
conn = sqlite3.connect(db, timeout=10)

codes = ['159338','510500','159845','159915','588000',
         '159928','512690','159996',
         '512800','512070',
         '159622','512170','513060',
         '512480','159819','159732',
         '159611','515030',
         '512400','515220','518880',
         '512890','159869','159227',
         '159792','513260','513100','513500']

print('=== 2026年28只ETF走势 ===')
print(f'{"代码":8s} {"名称":16s} {"1/2收盘":8s} {"最高":8s} {"最高日":10s} {"最新":8s} {"涨幅":8s}')
print('-' * 75)

for code in codes:
    rows = conn.execute('''
        SELECT date, close FROM etf_klines 
        WHERE code=? AND date>='2026-01-01' ORDER BY date
    ''', (code,)).fetchall()
    
    if not rows:
        continue
    
    closes = [r[1] for r in rows]
    dates = [r[0] for r in rows]
    
    jan2_close = closes[0]
    latest_close = closes[-1]
    max_close = max(closes)
    max_date = dates[closes.index(max_close)]
    total_chg = (latest_close - jan2_close) / jan2_close
    
    name_r = conn.execute('SELECT etf_name FROM etf_index_map WHERE etf_code=?', (code,)).fetchone()
    name = name_r[0] if name_r else code
    
    print(f'{code:8s} {name:16s} {jan2_close:8.3f} {max_close:8.3f} {max_date:10s} {latest_close:8.3f} {total_chg*100:7.1f}%')

print()

# 看2026年M3信号
print('=== 2026年M3信号（最近20次）===')
rows = conn.execute('''
    SELECT date, signal, top1_code, top1_momentum 
    FROM m3_tracking WHERE date>='2026-01-01' ORDER BY date DESC LIMIT 20
''').fetchall()

for r in rows:
    print(f'  {r[0]} {r[1]:12s} 第1名{r[2]} 动量{r[3]:.4f}')

print()

# 统计2026年信号分布
rows_all = conn.execute('''
    SELECT signal FROM m3_tracking WHERE date>='2026-01-01'
''').fetchall()
signals = {}
for (s,) in rows_all:
    signals[s] = signals.get(s, 0) + 1
print(f'2026年信号分布: {signals}')

print()

# 看看2026年哪些ETF涨了
print('=== 2026年涨幅前10的ETF ===')
all_chgs = []
for code in codes:
    rows = conn.execute('''
        SELECT date, close FROM etf_klines 
        WHERE code=? AND date>='2026-01-01' ORDER BY date
    ''', (code,)).fetchall()
    if len(rows) < 2:
        continue
    chg = (rows[-1][1] - rows[0][1]) / rows[0][1]
    name_r = conn.execute('SELECT etf_name FROM etf_index_map WHERE etf_code=?', (code,)).fetchone()
    name = name_r[0] if name_r else code
    all_chgs.append((code, name, chg, rows[0][1], rows[-1][1]))

all_chgs.sort(key=lambda x: -x[2])
for code, name, chg, start, end in all_chgs[:10]:
    print(f'  {code} {name:16s} {start:.3f}→{end:.3f} {chg*100:+.1f}%')

conn.close()
