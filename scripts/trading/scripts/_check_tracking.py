#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""对比ETF vs 对应行业指数的走势差异"""
import sqlite3, os, statistics
from db import DB_PATH

db = DB_PATH  # from db
conn = sqlite3.connect(db, timeout=10)

pairs = [
    ('512480', '半导体ETF', '000993', '中证全指半导体'),
    ('588000', '科创50ETF', '000688', '科创50'),
    ('159915', '创业板ETF', '399006', '创业板指'),
    ('512800', '银行ETF', '399986', '中证银行'),
    ('159928', '消费ETF', '399932', '中证消费'),
    ('512070', '保险ETF', '399809', '中证保险'),
    ('515030', '新能源车ETF', '399976', 'CS新能车'),
    ('159869', '游戏ETF', '399728', '中证动漫'),
]

for etf_code, etf_name, idx_code, idx_name in pairs:
    etf_rows = conn.execute('''
        SELECT date, close FROM etf_klines 
        WHERE code=? AND date>='2023-01-01' ORDER BY date
    ''', (etf_code,)).fetchall()
    
    idx_rows = conn.execute('''
        SELECT date, close FROM stock_klines 
        WHERE code=? AND date>='2023-01-01' ORDER BY date date
    ''', (idx_code,)).fetchall()
    
    if len(etf_rows) < 100 or len(idx_rows) < 100:
        print(f'{etf_name} vs {idx_name}: 数据不足 ETF={len(etf_rows)} 指数={len(idx_rows)}')
        continue
    
    etf_dict = {r[0]: r[1] for r in etf_rows}
    idx_dict = {r[0]: r[1] for r in idx_rows}
    common = sorted(set(etf_dict.keys()) & set(idx_dict.keys()))
    
    if len(common) < 100:
        print(f'{etf_name} vs {idx_name}: 共同交易日不足 {len(common)}')
        continue
    
    rets_e, rets_i = [], []
    for k in range(1, len(common)):
        re = (etf_dict[common[k]] - etf_dict[common[k-1]]) / etf_dict[common[k-1]]
        ri = (idx_dict[common[k]] - idx_dict[common[k-1]]) / idx_dict[common[k-1]]
        rets_e.append(re)
        rets_i.append(ri)
    
    n = len(rets_e)
    mx = statistics.mean(rets_e)
    my = statistics.mean(rets_i)
    cv = sum((rets_e[i]-mx)*(rets_i[i]-my) for i in range(n)) / n
    sx = statistics.stdev(rets_e)
    sy = statistics.stdev(rets_i)
    corr = cv / (sx * sy)
    
    diff = [rets_e[i] - rets_i[i] for i in range(n)]
    tracking_err = statistics.stdev(diff)
    avg_diff = statistics.mean(diff)
    
    print(f'{etf_name} vs {idx_name}:')
    print(f'  相关系数: {corr:.4f}')
    print(f'  跟踪误差: {tracking_err*100:.2f}%/天')
    print(f'  平均偏离: {avg_diff*100:.2f}%/天')
    print(f'  样本数: {n}天')
    print()

conn.close()
