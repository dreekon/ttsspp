#!/bin/bash
# 采集交易日历 —— launchd com.tickflow.tsp.calendar 在工作日 15:20 触发
#
# 两种模式：
#   eltdx 增量（工作日 15:20）：收盘后通达信才把当天标记为已交易，太早跑会漏掉
#   当天。这个时间点也在主流水线（19:00）之前，日历先就位回补脚本才能用上。
#   深交所全年（周六 10:00）：一次抓满 [今年, 明年]，含**未来日期** —— 通达信
#   只有真实交易过的日子，回答不了「12 月 15 号是不是交易日」。每周刷一次，
#   次年休市安排一公布（国务院通常在 11-12 月发）就自动补进来，不用人工记得。
#   周末跑是安全的：这里不读 is_trading_day，launchd 也不看交易日。
set -u
TSP_HOME="/Users/admin/projects/tsp"
cd "$TSP_HOME" || exit 1
PY="$TSP_HOME/scripts/trading/.venv/bin/python"
LOG="$TSP_HOME/data/trading_calendar_daily.log"

MODE="${1:-daily}"

if [ "$MODE" = "year" ]; then
    echo "[$(date '+%F %T')] ===== trading_calendar yearly start (szse) =====" >> "$LOG"
    # --year 0 = 当年 + 次年一次抓满; 次年没公布时深交所返空, 脚本会提示并跳过
    "$PY" "$TSP_HOME/scripts/ops/collect_trading_calendar.py" --year 0 >> "$LOG" 2>&1
else
    echo "[$(date '+%F %T')] ===== trading_calendar daily start (eltdx) =====" >> "$LOG"
    "$PY" "$TSP_HOME/scripts/ops/collect_trading_calendar.py" --days 45 >> "$LOG" 2>&1
fi
rc=$?
echo "[$(date '+%F %T')] ===== done rc=$rc =====" >> "$LOG"
exit $rc
