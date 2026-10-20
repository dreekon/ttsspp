#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""分析28只ETF同行业内的相关性"""
import sqlite3, os, statistics
from db import DB_PATH

db = DB_PATH  # from db
conn = sqlite3.connect(db, timeout=10)

# 按行业分组
groups = {
    '宽基': ['159338','510500','159845','159915','588000'],
    '消费': ['159928','512690','159996'],
    '金融': ['512800','512070'],
    '医药': ['159622','512170','513060'],
    '科技': ['512480','159732','159819'],
    '新能源': ['159611','515030'],
    '周期': ['512400','515220','518880'],
    '红利': ['512890'],
    '传媒': ['159869'],
    '军工': ['159227'],
    '跨境': ['513100','513500','513260','159792'],
}

placeholders = ','.join('?' * sum(len(v) for v in groups.values()))
all_codes = [c for v in groups.values() for c in v]
rows = conn.execute(f'''
    SELECT code, date, close FROM etf_klines 
    WHERE code IN ({placeholders}) AND date>='2021-01-01'
    ORDER BY code, date
''', all_codes).fetchall()

data = {}
for code, date, close in rows:
    if code not in data:
        data[code] = []
    data[code].append((date, close))

def calc_corr(c1, c2):
    d1 = {d:p for d,p in data[c1]}
    d2 = {d:p for d,p in data[c2]}
    common = sorted(set(d1.keys()) & set(d2.keys()))
    if len(common) < 100:
        return 0, 0
    rets1, rets2 = [], []
    for k in range(1, len(common)):
        r1 = (d1[common[k]] - d1[common[k-1]]) / d1[common[k-1]]
        r2 = (d2[common[k]] - d2[common[k-1]]) / d2[common[k-1]]
        rets1.append(r1)
        rets2.append(r2)
    n = len(rets1)
    if n < 100:
        return 0, n
    mx = statistics.mean(rets1)
    my = statistics.mean(rets2)
    cv = sum((rets1[i]-mx)*(rets2[i]-my) for i in range(n)) / n
    sx = statistics.stdev(rets1)
    sy = statistics.stdev(rets2)
    return cv / (sx * sy), n

print('=== 行业内相关性分析 ===')
print()
for group, codes in groups.items():
    if len(codes) < 2:
        print(f'{group}: 仅1只，无需合并')
        continue
    
    pairs = []
    for i in range(len(codes)):
        for j in range(i+1, len(codes)):
            corr, n = calc_corr(codes[i], codes[j])
            pairs.append((corr, codes[i], codes[j], n))
    
    avg_corr = statistics.mean(p[0] for p in pairs) if pairs else 0
    print(f'{group} ({len(codes)}只): 平均相关系数 {avg_corr:.4f}')
    for corr, c1, c2, n in pairs:
        tag = ' ⚠️ 高度同质' if corr > 0.85 else (' 👀 可考虑' if corr > 0.8 else '')
        print(f'  {c1} x {c2}: {corr:.4f} ({n}天){tag}')
    print()

# 跨行业高相关
print('=== 跨行业高相关（>0.8）===')
print()
groups_list = list(groups.items())
for i in range(len(groups_list)):
    for j in range(i+1, len(groups_list)):
        g1, cs1 = groups_list[i]
        g2, cs2 = groups_list[j]
        for c1 in cs1:
            for c2 in cs2:
                corr, n = calc_corr(c1, c2)
                if corr > 0.8:
                    print(f'  {corr:.4f}  {c1}({g1}) x {c2}({g2})  ({n}天)')

conn.close()
