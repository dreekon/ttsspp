#!/bin/bash
# ETF/LOF 除权因子采集 + enriched 重算（每日盘后，紧跟 daily_pipeline）
#
# 背景：daily_pipeline 的 ETF 除权因子走 TickFlow，Free 档覆盖极低（32/2267），
# 其余 ETF 一旦份额拆分/大分红就会在 kline_etf_enriched 上留价格断层。
# 本脚本用 LGDB 日k 的 pre_close 反推 ex_factor 补齐缺口（方案 B），
# 再对含事件的标的做一次 enriched 局部重算。
#
# 幂等：采集按 (symbol, trade_date) 去重、TickFlow 值优先；重算只覆盖受影响标的。
# 触发：launchd com.tickflow.tsp.etfadj，每日 19:45（daily_pipeline 19:00 之后）
set -uo pipefail

REPO="/Users/admin/projects/tsp"
PY="$REPO/scripts/trading/.venv/bin/python"       # 采集（需 requests+polars）
PY_BE="$REPO/backend/.venv/bin/python"                 # 重算（需 pydantic+app 依赖）
SCRIPT="$REPO/scripts/trading/scripts/collect_etf_adj_factor.py"
LOG="$REPO/scripts/trading/logs/collect_etf_adj_factor.log"
DAYS=30   # 增量窗口：每次重扫最近 30 年不会漏事件，代价约 2 分钟

mkdir -p "$(dirname "$LOG")"
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

cd "$REPO" 2>/dev/null || { log "FATAL repo not found: $REPO"; exit 1; }
log "=== start pid=$$ ==="

[ -x "$PY" ] || { log "FATAL python not found: $PY"; exit 1; }
[ -f "$SCRIPT" ] || { log "FATAL script not found: $SCRIPT"; exit 1; }

# 1) 采集因子（幂等合并，失败不影响已有表）
"$PY" "$SCRIPT" --years 11 >>"$LOG" 2>&1
rc=$?
log "collect rc=$rc"
if [ "$rc" -ne 0 ]; then
  log "WARN 采集返回 $rc，跳过重算"
  exit "$rc"
fi

# 2) 对含事件的标的做 enriched 局部重算
"$PY_BE" - >>"$LOG" 2>&1 <<'PYEOF'
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, "/Users/admin/projects/tsp/backend")
import polars as pl
from app.indicators.pipeline import recompute_daily_symbols
from app.tickflow.repository import DataStore, KlineRepository

DATA = Path("/Users/admin/projects/tsp/data")
f = pl.read_parquet(DATA / "adj_factor_etf" / "all.parquet")
if f.is_empty():
    print("因子表为空，跳过重算")
    raise SystemExit(0)

syms = sorted(f["symbol"].unique().to_list())
start = f["trade_date"].min()
print(f"重算 {len(syms)} 只 ETF，起点 {start}")
store = DataStore(DATA)
repo = KlineRepository(store)
n = recompute_daily_symbols(repo, "etf", start=start, symbols=syms)
print(f"重算完成，{n} 行")
PYEOF
rc=$?
log "recompute rc=$rc"
log "=== done ==="
exit "$rc"
