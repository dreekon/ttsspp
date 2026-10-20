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
# 5分钟K线采集（15:10 触发）
# 失败自动重试最多3次，每次间隔60秒
# 完成后在群里播报结果

BASE_DIR="${TSP_HOME}/scripts/trading/scripts"
VENV_PYTHON="${TSP_HOME}/scripts/trading/.venv/bin/python3"
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/minute_kline_${DATE}.log"
CHAT="feishu:oc_0c38a68806cd127f00f2999ee151da44"

mkdir -p "$LOG_DIR"

echo "===== 5分钟K线采集开始 $(date) =====" | tee "$LOG_FILE"

MAX_RETRIES=3
RETRY_DELAY=60
EXIT_CODE=1

for ((i=1; i<=MAX_RETRIES; i++)); do
    echo "[尝试 $i/$MAX_RETRIES] $(date)" | tee -a "$LOG_FILE"
    cd "$BASE_DIR"
    $VENV_PYTHON daily_minute_kline_collect.py >> "$LOG_FILE" 2>&1
    EXIT_CODE=$?

    if [ $EXIT_CODE -eq 0 ]; then
        echo "===== 5分钟K线采集成功 $(date) =====" | tee -a "$LOG_FILE"
        break
    fi

    echo "⚠️ 第 $i 次失败(exit=$EXIT_CODE)，$RETRY_DELAY 秒后重试..." | tee -a "$LOG_FILE"
    if [ $i -lt $MAX_RETRIES ]; then
        sleep $RETRY_DELAY
    fi
done

# 解析结果（输出格式: "ETF: 196 条 | 完成"）
ETF_LINE=$(grep -oP 'ETF: \K\d+(?= 条)' "$LOG_FILE" | tail -1)
IDX_LINE=$(grep -oP '指数: \K\d+(?= 条)' "$LOG_FILE" | tail -1)
TOTAL_LINE=$(grep -oP '合计: \K\d+(?= 条)' "$LOG_FILE" | tail -1)

if [ $EXIT_CODE -eq 0 ]; then
    MSG="✅ 5分钟K线采集完成

ETF: ${ETF_LINE:-0} 条 · 指数: ${IDX_LINE:-0} 条 · 合计: ${TOTAL_LINE:-0} 条
重试: $((i-1)) 次"
else
    MSG="❌ 5分钟K线采集失败（重试${MAX_RETRIES}次后）
最后错误: exit=$EXIT_CODE
日志: $LOG_FILE"
fi

echo "$MSG" | tee -a "$LOG_FILE"
cd "$BASE_DIR" && hermes send -t "$CHAT" "$MSG" 2>/dev/null

exit $EXIT_CODE
