#!/bin/bash
# TSP 每日数据更新报告 —— 等数据就绪后推送到任务看板
# 由 launchd com.tickflow.tsp.datareport 在工作日 16:30 触发，--wait 会轮询到 19:50
set -u
TSP_HOME="/Users/admin/projects/tsp"
cd "$TSP_HOME" || exit 1
PY="$TSP_HOME/backend/.venv/bin/python"
LOG="$TSP_HOME/data/user_data/data_report.log"

echo "[$(date '+%F %T')] ===== daily_data_report start =====" >> "$LOG"
"$PY" -u "$TSP_HOME/scripts/daily_data_report.py" --wait >> "$LOG" 2>&1
rc=$?
echo "[$(date '+%F %T')] ===== daily_data_report done rc=$rc =====" >> "$LOG"
exit $rc
