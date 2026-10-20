#!/vol1/1000/appdata/tsp/scripts/trading-agents/.venv/bin/python3
"""
监控半导体(512480)和消费电子(159732)的冲高机会
当反弹到指定价位时通知用户卖出

安静模式：无信号时静默退出
"""
import sys, os, json, re
import requests
from datetime import datetime, time

# ── 配置 ──
WATCH_CODES = {
    '512480': {'name': '半导体ETF', 'cost': 1.114, 'sell_targets': [1.114, 1.12, 1.14]},
    '159732': {'name': '消费电子ETF', 'cost': 1.461, 'sell_targets': [1.44, 1.46]},
}

STATE_FILE = os.path.expanduser('~/.hermes/profiles/analyst/scripts/.track_sell_state.json')

# ── 交易时段判断 ──
now = datetime.now()
current_t = now.time()
time_str = now.strftime("%H:%M")

IS_TRADING = (time(9, 15) <= current_t <= time(11, 30)) or (time(13, 0) <= current_t <= time(15, 0))

if not IS_TRADING:
    sys.exit(0)

# ── 拉实时行情 ──
def fetch_prices(codes):
    """腾讯实时行情"""
    batch = ",".join(f"sh{c}" if c.startswith(('5','6')) else f"sz{c}" for c in codes)
    try:
        r = requests.get(f"http://qt.gtimg.cn/q={batch}", timeout=10)
        r.encoding = 'gbk'
    except:
        return {}
    
    prices = {}
    for code in codes:
        prefix = f"sh{code}" if code.startswith(('5','6')) else f"sz{code}"
        m = re.search(rf'{prefix}="([^"]+)"', r.text)
        if m:
            parts = m.group(1).split('~')
            if len(parts) > 34:
                prices[code] = {
                    'name': parts[1],
                    'price': float(parts[3]) if parts[3] else 0,
                    'preclose': float(parts[4]) if parts[4] else 0,
                    'chg': float(parts[32]) if parts[32] else 0,
                    'high': float(parts[33]) if parts[33] else 0,
                    'low': float(parts[34]) if parts[34] else 0,
                    'vol': int(parts[6]) if parts[6] else 0,
                    'ts': parts[30],
                }
    return prices

# ── 读取上次状态 ──
last_state = {}
if os.path.exists(STATE_FILE):
    try:
        with open(STATE_FILE) as f:
            last_state = json.load(f)
    except:
        pass

# ── 分析信号 ──
prices = fetch_prices(list(WATCH_CODES.keys()))
if not prices:
    sys.exit(0)

signals = []
current_state = {}

for code, cfg in WATCH_CODES.items():
    data = prices.get(code)
    if not data or data['price'] <= 0:
        continue
    
    price = data['price']
    chg = data['chg']
    cost = cfg['cost']
    pnl_pct = (price - cost) / cost * 100
    
    current_state[code] = {
        'price': price,
        'chg': chg,
        'pnl_pct': round(pnl_pct, 2),
        'ts': data['ts'],
    }
    
    # 检查是否达到卖出目标
    prev_price = last_state.get(code, {}).get('price', 0)
    
    # 已触发过的目标不再重复提醒
    triggered = last_state.get(code, {}).get('triggered_targets', [])
    
    for target in cfg['sell_targets']:
        if target in triggered:
            continue
        
        # 价格达到或超过目标价
        if price >= target:
            # 确认不是虚晃（从下方突破）
            if prev_price > 0 and prev_price < target:
                signals.append({
                    'code': code,
                    'name': cfg['name'],
                    'price': price,
                    'target': target,
                    'chg': chg,
                    'pnl_pct': round(pnl_pct, 2),
                    'vol': data['vol'],
                    'ts': data['ts'],
                })
                current_state[code].setdefault('triggered_targets', []).append(target)

# ── 保存状态 ──
with open(STATE_FILE, 'w') as f:
    json.dump(current_state, f)

# ── 输出信号 ──
if not signals:
    sys.exit(0)

# 有信号才输出
for s in signals:
    print(f"🚨 {s['name']}({s['code']}) 达到目标价!")
    print(f"   现价: {s['price']:.3f}  目标: {s['target']:.3f}")
    print(f"   今日涨幅: {s['chg']:+.2f}%  盈亏: {s['pnl_pct']:+.2f}%")
    print(f"   时间: {s['ts']}")
    print(f"   建议: 卖出部分仓位")
    print()
