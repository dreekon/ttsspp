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
# 长任务进度监视器——检测活跃的codex/WorkBuddy/pytest等后台任务，有变化才输出（无输出=cron静默）
# 机制：当前状态hash存 ~/.hermes/cache/longtask_state.hash，与上次不同才打印详情

STATE_FILE="${TSP_HOME}/scripts/trading/.hermes/cache/longtask_state.hash"
mkdir -p "$(dirname "$STATE_FILE")"

report=""

# 1. codex exec 进程
CODEX_PIDS=$(pgrep -f 'codex exec' 2>/dev/null | head -3)
if [ -n "$CODEX_PIDS" ]; then
    CODex_COUNT=$(echo "$CODEX_PIDS" | wc -l | tr -d ' ')
    # 找到最新session jsonl，提取已用tokens(近似进度)
    LATEST_SESSION=$(ls -t ~/.codex/sessions/$(date +%Y)/$(date +%m)/$(date +%d)/*.jsonl 2>/dev/null | head -1)
    if [ -n "$LATEST_SESSION" ]; then
        AGE_MIN=$(( ($(date +%s) - $(stat -f %m "$LATEST_SESSION")) / 60 ))
        TOKENS=$(grep -o '"total_token_usage[^}]*}' "$LATEST_SESSION" 2>/dev/null | tail -1 | head -c 200)
        report="codex运行中: ${CODex_COUNT}个进程, 会话${AGE_MIN}分钟前仍活跃"
    else
        report="codex运行中: ${CODex_COUNT}个进程"
    fi
fi

# 2. codebuddy(WorkBuddy CLI)进程
WB_PIDS=$(pgrep -f 'codebuddy -p' 2>/dev/null | head -3)
if [ -n "$WB_PIDS" ]; then
    WB_COUNT=$(echo "$WB_PIDS" | wc -l | tr -d ' ')
    report="${report:+$report; }WorkBuddy运行中: ${WB_COUNT}个进程"
fi

# 3. pytest进程
PYTEST_PIDS=$(pgrep -f 'pytest tests' 2>/dev/null | head -2)
if [ -n "$PYTEST_PIDS" ]; then
    report="${report:+$report; }pytest运行中"
fi

# 4. 关键git仓库有未提交变更(工作区脏=任务可能进行中)
for repo in /Users/admin/projects/tick-stock-panel ${TSP_HOME}/scripts/trading; do
    if [ -d "$repo/.git" ]; then
        DIRTY=$(git -C "$repo" status --porcelain 2>/dev/null | grep -vE '^\?\?|news/raw/|\.bak$' | grep -E '\.(py|sh|ts|tsx|js|md|toml|yaml)' | wc -l | tr -d ' ')
        if [ "$DIRTY" -gt 0 ]; then
            report="${report:+$report; }$(basename $repo)有${DIRTY}个未提交文件"
        fi
    fi
done

# 无任务 → 静默(空输出, no_agent cron不发消息)
[ -z "$report" ] && exit 0

# 有任务 → 与上次状态比对,相同则静默
CURRENT_HASH=$(echo "$report" | md5 -q)
LAST_HASH=$(cat "$STATE_FILE" 2>/dev/null)
if [ "$CURRENT_HASH" = "$LAST_HASH" ]; then
    exit 0  # 状态没变化,静默
fi

echo "$report" > /dev/null  # 确保非空
echo "$CURRENT_HASH" > "$STATE_FILE"
echo "📋 长任务进度: $report"
