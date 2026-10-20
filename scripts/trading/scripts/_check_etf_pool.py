#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""查ETF名字，按行业分类"""
import sqlite3, os, requests, re
from db import DB_PATH

db = DB_PATH  # from db
conn = sqlite3.connect(db, timeout=10)

# 数据>1000天且2021前上市的ETF
rows = conn.execute('''
    SELECT code, COUNT(*) as days, MIN(date) as mind
    FROM etf_klines 
    WHERE (code LIKE '51____' OR code LIKE '15____')
    AND date >= '2021-01-04'
    GROUP BY code
    HAVING days > 1000 AND mind <= '2021-01-04'
    ORDER BY days DESC
''').fetchall()

codes = [r[0] for r in rows]
print(f'符合条件（2021前上市+数据>1000天）: {len(codes)} 只')
print()

# 查名字
names = {}
for i in range(0, len(codes), 20):
    batch = codes[i:i+20]
    q = ','.join(f'sh{c}' if c.startswith('5') else f'sz{c}' for c in batch)
    try:
        r = requests.get(f'http://qt.gtimg.cn/q={q}', timeout=10)
        r.encoding = 'gbk'
        for c in batch:
            prefix = 'sh' if c.startswith('5') else 'sz'
            m = re.search(rf'{prefix}{c}=\"([^\"]+)\"', r.text)
            if m:
                parts = m.group(1).split('~')
                names[c] = parts[2] if len(parts) > 2 else '?'
            else:
                names[c] = '?'
    except:
        pass

# 按行业分组
categories = {
    '宽基': ['沪深300','中证500','中证1000','创业板','科创50','上证50','MSCI','A50','双创','综指','中证800'],
    '半导体': ['半导体','芯片','集成电路'],
    '消费电子': ['消费电子','电子'],
    '人工智能/机器人': ['人工智能','AI','机器人'],
    '通信/计算机': ['通信','5G','云计算','大数据','计算机','软件','信创','数字经济'],
    '新能源': ['新能源','光伏','风电','电池','储能','碳中和'],
    '新能源车': ['新能源车','智能汽车','汽车'],
    '消费': ['消费','食品','饮料','白酒','酒'],
    '医药': ['医药','医疗','创新药','生物','疫苗','中药'],
    '金融': ['银行','保险','证券','金融','地产'],
    '军工': ['军工','国防','航天'],
    '有色/资源': ['有色','资源','稀土','钢铁','化工','材料'],
    '煤炭': ['煤炭','能源'],
    '黄金': ['黄金'],
    '红利/价值': ['红利','价值','股息'],
    '传媒/游戏': ['传媒','游戏','影视','文娱'],
    '家电': ['家电'],
    '跨境': ['纳指','标普','恒生','港股','H股','中概','互联网'],
    '电力/公用': ['电力','公用'],
    '农业': ['农业','养殖','畜牧'],
    '其他': []
}

categorized = {k: [] for k in categories}
uncategorized = []

for code in codes:
    name = names.get(code, '?')
    found = False
    for cat, keywords in categories.items():
        for kw in keywords:
            if kw in name:
                categorized[cat].append((code, name))
                found = True
                break
        if found:
            break
    if not found:
        uncategorized.append((code, name))

for cat, items in categorized.items():
    if items:
        print(f'{cat} ({len(items)}只):')
        for code, name in items:
            print(f'  {code} {name}')

if uncategorized:
    print(f'\n未分类 ({len(uncategorized)}只):')
    for code, name in uncategorized:
        print(f'  {code} {name}')

conn.close()
