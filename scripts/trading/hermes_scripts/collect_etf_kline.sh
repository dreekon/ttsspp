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
# ETF日K线增量采集（新浪）— 15:10 触发，独立于个股
# 只采集S8 15只ETF，快

LOCKFILE="/tmp/etf_kline.lock"

if [ -f "$LOCKFILE" ]; then
    OLD_PID=$(cat "$LOCKFILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        echo "⚠️ 上次采集仍在运行(PID=$OLD_PID)，跳过"
        exit 0
    fi
    rm -f "$LOCKFILE"
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE"' EXIT

BASE_DIR="${TSP_HOME}/scripts/trading/scripts"
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/etf_kline_${DATE}.log"

mkdir -p "$LOG_DIR"

echo "===== ETF日K线采集开始 $(date) =====" | tee "$LOG_FILE"

cd "$BASE_DIR"
python3 -c "
import sqlite3, urllib.request, time
from datetime import datetime

# 2026-10-22：原 '/Users/admin/projects/data/trading_data.db' 已不存在（DB 迁远程 StockDB）。
# 本脚本依赖本地 sqlite3 + INSERT OR REPLACE 写 etf_klines，无法直接写远程 DuckDB。
# 故显式失败并给出指引，避免 sqlite3.connect('') 静默开空库后崩在 no such table。
import os, sys as _sys
db = os.environ.get('TRADING_DB_PATH', '')
if not db or not os.path.exists(db):
    _sys.stderr.write('[collect_etf_kline] 未配置可用的本地 SQLite 路径，已跳过采集。\n')
    _sys.stderr.write('  原因: DB 已迁移到远程 StockDB(http://10.10.10.10:8000, DuckDB)。\n')
    _sys.stderr.write('  处理: 该脚本为旧 SQLite 时代产物；ETF 日K 现由 TSP 的 ETF 数据源同步。\n')
    _sys.stderr.write('        若确需本地回退，export TRADING_DB_PATH=/path/to/x.db\n')
    _sys.exit(0)
conn = sqlite3.connect(db, timeout=30)

# S8 ETF
s8_codes = {
    '159915':'sz159915','510300':'sh510300','588000':'sh588000',
    '513100':'sh513100','513030':'sh513030','513520':'sh513520',
    '513310':'sh513310','501225':'sh501225','513290':'sh513290',
    '518880':'sh518880','159985':'sz159985','160723':'sz160723',
    '512890':'sh512890','161716':'sz161716','511880':'sh511880',
}

today = datetime.now().strftime('%Y-%m-%d')
count = 0
errors = 0
for code, qt_code in s8_codes.items():
    url = f'http://qt.gtimg.cn/q={qt_code}'
    try:
        resp = urllib.request.urlopen(url, timeout=10)
        text = resp.read().decode('gbk')
        parts = text.split('~')
        if len(parts) > 37:
            name = parts[1]
            open_p = float(parts[5]) if parts[5] else 0
            close = float(parts[3]) if parts[3] else 0
            price = float(parts[4]) if parts[4] else 0
            high = float(parts[33]) if parts[33] else 0
            low = float(parts[34]) if parts[34] else 0
            volume = float(parts[6]) if parts[6] else 0
            amount = float(parts[37]) if parts[37] else 0
            pct = round((price - close) / close * 100, 2) if close > 0 else 0

            exists = conn.execute('SELECT COUNT(*) FROM etf_klines WHERE code=? AND date=?', (code, today)).fetchone()[0]
            if exists == 0:
                conn.execute('''INSERT OR REPLACE INTO etf_klines 
                    (code, date, open, high, low, close, volume, amount,
                     preclose, pctChg, source, adjust_type, fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (code, today, open_p, high, low, price, volume, amount,
                     close, pct, 'tencent', 'none', datetime.now().isoformat()))
                count += 1
                print(f'  ✅ {code} {name} 收{price:.3f} {pct:+.2f}%')
            else:
                print(f'  ⏭️ {code} {name} 已有')
    except Exception as e:
        errors += 1
        print(f'  ❌ {code} {e}')

conn.commit()
conn.close()
print(f'\\n✅ ETF采集: {count}条新增, {errors}条失败')
" >> "$LOG_FILE" 2>&1

EXIT_CODE=$?

echo "===== ETF日K线采集结束 $(date) exit=$EXIT_CODE =====" | tee -a "$LOG_FILE"

exit $EXIT_CODE