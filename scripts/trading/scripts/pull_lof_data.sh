#!/bin/bash

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
if [ -z "${TSP_HOME:-}" ]; then
  _tsp_src="$0"
  [ -n "${BASH_SOURCE:-}" ] && _tsp_src="$BASH_SOURCE"
  _tsp_d="$(cd "$(dirname "$_tsp_src")" 2>/dev/null && pwd || echo "$PWD")"
  while [ "$_tsp_d" != "/" ] && [ -n "$_tsp_d" ]; do
    [ -d "$_tsp_d/backend" ] && [ -d "$_tsp_d/scripts" ] && break
    _tsp_d="$(dirname "$_tsp_d")"
  done
  TSP_HOME="${_tsp_d:-$HOME/projects/tsp}"
  unset _tsp_src _tsp_d
fi
export TSP_HOME
# 拉取缺失的LOF/ETF数据（新浪不复权）
# 直接用curl，不走Python网络库

DB="${TRADING_DB_PATH:-${TSP_HOME}/scripts/trading/projects/data/trading_data.db}"
CODES=(
    160723 161127 161226 161716 162411 162415 162719 501225
    159509 159582 159667 159852 159919 159941 159985 159995
    512200 512980 513030 513090 513290 513310 513520 563230 511880
)

# 先检查哪些已有数据
echo "=== 检查已有数据 ==="
NEED=()
for code in "${CODES[@]}"; do
    cnt=$(sqlite3 "$DB" "SELECT COUNT(*) FROM stock_klines WHERE code='$code' AND source='sina' AND adjust_type='raw'")
    if [ "$cnt" -gt 0 ]; then
        echo "  [$code] 已有数据"
    else
        NEED+=("$code")
    fi
done

echo ""
echo "目标: ${#CODES[@]} 只"
echo "需拉取: ${#NEED[@]} 只"
echo ""

ok=0
fail=0
for code in "${NEED[@]}"; do
    echo -n "  [$code] 拉取中... "
    if [[ "$code" == 6* ]]; then
        prefix="sh"
    else
        prefix="sz"
    fi
    
    url="http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol=${prefix}${code}&scale=240&ma=no&datalen=800"
    
    raw=$(curl -sL --max-time 15 "$url" 2>/dev/null)
    if [ -z "$raw" ] || [ "$raw" = "null" ]; then
        echo "无数据"
        fail=$((fail+1))
        continue
    fi
    
    # 用Python解析JSON并插入
    inserted=$(${TSP_HOME}/scripts/trading-agents/.venv/bin/python3 -c "
import json, sqlite3
data = json.loads('''$raw''')
if not data:
    print(0)
else:
    conn = sqlite3.connect('$DB', timeout=10)
    conn.execute('PRAGMA journal_mode=WAL')
    cur = conn.cursor()
    ins = 0
    for item in data:
        try:
            cur.execute('''INSERT OR IGNORE INTO stock_klines
                (code, date, open, high, low, close, volume, amount, adjust_type, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'raw', 'sina')''',
                ('$code', item['day'],
                 float(item['open']), float(item['high']),
                 float(item['low']), float(item['close']),
                 int(item['volume'])))
            if cur.rowcount > 0:
                ins += 1
        except:
            pass
    conn.commit()
    conn.close()
    print(ins)
    " 2>/dev/null)
    
    echo "OK ${inserted}行"
    ok=$((ok+1))
    sleep 0.3
done

echo ""
echo "完成: 成功=$ok, 失败=$fail"
