#!/bin/bash
# 采集交易日历 —— launchd com.tickflow.tsp.calendar 在工作日 15:20 触发
#
# 两种模式：
#   axdata 全量（工作日 15:20）：从本机 AxData `trade_cal` 表一次拉全量
#   （1990-12-19 起，含未来日期到当年年末），幂等写入，不依赖滚动窗口。
#   这个时间点也在主流水线（19:00）之前，日历先就位回补脚本才能用上。
#   深交所全年（周六 10:00）：AxData 覆盖到当年年末，次年休市安排要等国务院
#   公布后数据侧才补；在那之前用深交所月历接口一次抓满 [当年, 次年]，
#   含**未来日期**。每周刷一次，次年安排一公布就自动补进来，不用人工记得。
#   周末跑是安全的：这里不读 is_trading_day，launchd 也不看交易日。
#
# 2026-11-24 从 eltdx（通达信 7709）切到 AxData `trade_cal`：
# 覆盖从 2006-01-04 扩到 1990-12-19（与本地 kline_daily 分区起点对齐），
# 且去掉 eltdx 的 Non-Commercial 许可依赖与原生库。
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
    echo "[$(date '+%F %T')] ===== trading_calendar daily start (axdata) =====" >> "$LOG"
    "$PY" "$TSP_HOME/scripts/ops/collect_trading_calendar.py" >> "$LOG" 2>&1
fi
rc=$?
echo "[$(date '+%F %T')] ===== done rc=$rc =====" >> "$LOG"
exit $rc
