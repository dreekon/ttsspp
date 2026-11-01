#!/bin/bash
# 每日采集交易日历（eltdx / 通达信）—— 由 launchd com.tickflow.tsp.calendar 在工作日 15:20 触发
#
# 为什么在 15:20：收盘后通达信才把当天标记为已交易，太早跑会漏掉当天。
# 这个时间点也在主流水线（19:00）之前，日历先就位，回补脚本才能用上。
set -u
TSP_HOME="/Users/admin/projects/tsp"
cd "$TSP_HOME" || exit 1
PY="$TSP_HOME/scripts/trading/.venv/bin/python"
LOG="$TSP_HOME/data/trading_calendar_daily.log"

echo "[$(date '+%F %T')] ===== trading_calendar daily start =====" >> "$LOG"
"$PY" "$TSP_HOME/scripts/ops/collect_trading_calendar.py" --days 45 >> "$LOG" 2>&1
rc=$?
echo "[$(date '+%F %T')] ===== done rc=$rc =====" >> "$LOG"
exit $rc
