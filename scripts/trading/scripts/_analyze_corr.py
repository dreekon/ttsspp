#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""分析28只ETF两两相关性，找出高相关对"""
import sqlite3, os, statistics
from db import DB_PATH

db = DB_PATH  # from db
conn = sqlite3.connect(db, timeout=10)

pool = [
    '159338','510500','159845','159915','588000',
    '159928','512690','159996',
    '512800','512070',
    '159622','512170','513060',
    '512480','159732','159819',
    '159611','515030',
    '512400','515220','518880',
    '512890',
    '159869',
    '159227',
    '513100','513500','513260','159792',
]

placeholders = ','.join('?' * len(pool))
rows = conn.execute(f'''
    SELECT code, date, close FROM etf_klines 
    WHERE code IN ({placeholders}) AND date>='2021-01-01'
    ORDER BY code, date
''', pool).fetchall()

data = {}
for code, date, close in rows:
    if code not in data:
        data[code] = []
    data[code].append((date, close))

codes = list(data.keys())
high_pairs = []

for i in range(len(codes)):
    for j in range(i+1, len(codes)):
        c1, c2 = codes[i], codes[j]
        d1 = {d:p for d,p in data[c1]}
        d2 = {d:p for d,p in data[c2]}
        common = sorted(set(d1.keys()) & set(d2.keys()))
        if len(common) < 100:
            continue
        rets1, rets2 = [], []
        for k in range(1, len(common)):
            r1 = (d1[common[k]] - d1[common[k-1]]) / d1[common[k-1]]
            r2 = (d2[common[k]] - d2[common[k-1]]) / d2[common[k-1]]
            rets1.append(r1)
            rets2.append(r2)
        n = len(rets1)
        if n < 100:
            continue
        mx = statistics.mean(rets1)
        my = statistics.mean(rets2)
        cv = sum((rets1[i]-mx)*(rets2[i]-my) for i in range(n)) / n
        sx = statistics.stdev(rets1)
        sy = statistics.stdev(rets2)
        corr = cv / (sx * sy)
        if corr > 0.8:
            high_pairs.append((corr, c1, c2, n))

high_pairs.sort(reverse=True)

print(f'共 {len(high_pairs)} 对高相关（>0.8）\n')
for corr, c1, c2, n in high_pairs:
    print(f'  {corr:.4f}  {c1} x {c2}  ({n}天)')

conn.close()
