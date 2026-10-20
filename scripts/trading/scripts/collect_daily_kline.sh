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
# 日K线增量采集（Baostock）— 18:00 触发
# 失败自动重试最多3次，每次间隔120秒
# 完成后在群里播报结果

LOCKFILE="/tmp/daily_kline.lock"

# 互斥锁：防止重复触发
if [ -f "$LOCKFILE" ]; then
    OLD_PID=$(cat "$LOCKFILE")
    if kill -0 "$OLD_PID" 2>/dev/null; then
        echo "⚠️ 上次采集仍在运行(PID=$OLD_PID)，跳过本次触发"
        exit 0
    fi
    echo "⚠️ 上次采集已退出但锁残留，清理后继续"
    rm -f "$LOCKFILE"
fi
echo $$ > "$LOCKFILE"
trap 'rm -f "$LOCKFILE"' EXIT

BASE_DIR="${TSP_HOME}/scripts/trading/scripts"
VENV_PYTHON="${TSP_HOME}/scripts/trading/.venv/bin/python3"
LOG_DIR="${TSP_HOME}/scripts/trading/logs"
DATE=$(date +%Y-%m-%d)
LOG_FILE="${LOG_DIR}/daily_kline_${DATE}.log"
CHAT="feishu:oc_0c38a68806cd127f00f2999ee151da44"

mkdir -p "$LOG_DIR"

echo "===== 日K线采集开始 $(date) =====" | tee "$LOG_FILE"

MAX_RETRIES=3
RETRY_DELAY=120
EXIT_CODE=1

for ((i=1; i<=MAX_RETRIES; i++)); do
    echo "[尝试 $i/$MAX_RETRIES] $(date)" | tee -a "$LOG_FILE"
    cd "$BASE_DIR"
    $VENV_PYTHON daily_kline_incremental.py >> "$LOG_FILE" 2>&1
    EXIT_CODE=$?

    if [ $EXIT_CODE -eq 0 ]; then
        echo "===== 日K线采集成功 $(date) =====" | tee -a "$LOG_FILE"
        break
    fi

    echo "⚠️ 第 $i 次失败(exit=$EXIT_CODE)，$RETRY_DELAY 秒后重试..." | tee -a "$LOG_FILE"
    if [ $i -lt $MAX_RETRIES ]; then
        sleep $RETRY_DELAY
    fi
done

# 解析日K线结果
OK=$(grep -oP '个股: ok=\K\d+' "$LOG_FILE" | tail -1)
EMPTY=$(grep -oP '个股: ok=\d+ empty=\K\d+' "$LOG_FILE" | tail -1)
FAIL=$(grep -oP '个股: ok=\d+ empty=\d+ fail=\K\d+' "$LOG_FILE" | tail -1)
ROWS=$(grep -oP '新增 \K\d+' "$LOG_FILE" | tail -1)
DURATION=$(grep -oP '完成.*?耗时 \K[^ ]+' "$LOG_FILE" | tail -1)
NAV_N=$(grep -oP '净值: \K\d+' "$LOG_FILE" | tail -1)

# 合成播报
if [ $EXIT_CODE -eq 0 ]; then
    if [ "$ROWS" = "0" ] || [ -z "$ROWS" ]; then
        MSG="ℹ️ 日K线采集完成（无新数据）

日K线: 已拉${OK:-0}只 · 写入${ROWS:-0}行 · 耗时${DURATION:-N/A}
净值: ${NAV_N:-0}只更新
重试: $((i-1)) 次"
    else
        MSG="✅ 日K线采集完成

日K线: 已拉${OK:-0}只 · 写入${ROWS:-0}行 · 耗时${DURATION:-N/A}
净值: ${NAV_N:-0}只更新
重试: $((i-1)) 次"
    fi
else
    MSG="⚠️ 日K线采集失败
日K线: exit=$EXIT_CODE
日志: $LOG_FILE"
fi

echo "$MSG" | tee -a "$LOG_FILE"
cd "$BASE_DIR" && hermes send -t "$CHAT" "$MSG" 2>/dev/null

exit $EXIT_CODE
