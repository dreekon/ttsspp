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
# 每日 00:00 执行：全量同步所有 profile 的 cron 脚本到 projects/trading/cron/
# 按 profile 分目录存放，保持只读镜像

BASE="${TSP_HOME}/scripts/trading/projects/trading/cron"
SRC_DEFAULT="${TSP_HOME}/scripts/trading/hermes_scripts/"
SRC_ANALYST="${TSP_HOME}/scripts/trading/.hermes/profiles/analyst/scripts/"
SRC_CODER="${TSP_HOME}/scripts/trading/.hermes/profiles/coder/scripts/"
SRC_AUDIT="${TSP_HOME}/scripts/trading/.hermes/profiles/audit/scripts/"

echo "=== 同步 Hermes Cron 脚本到 trading/cron ==="
echo "时间: $(date '+%Y-%m-%d %H:%M')"
echo ""

# default（我）
mkdir -p "$BASE/master"
rsync -a --delete --exclude='.git' --exclude='__pycache__' --exclude='.track_tech_state.json' "$SRC_DEFAULT" "$BASE/master/"
echo "✅ master: $SRC_DEFAULT → $BASE/master/"

# analyst
if [ -d "$SRC_ANALYST" ]; then
    mkdir -p "$BASE/analyst"
    rsync -a --delete "$SRC_ANALYST" "$BASE/analyst/"
    echo "✅ analyst: $SRC_ANALYST → $BASE/analyst/"
else
    echo "⚠️ analyst: 无 scripts 目录"
fi

# coder
if [ -d "$SRC_CODER" ]; then
    mkdir -p "$BASE/coder"
    rsync -a --delete "$SRC_CODER" "$BASE/coder/"
    echo "✅ coder: $SRC_CODER → $BASE/coder/"
else
    echo "⚠️ coder: 无 scripts 目录"
fi

# audit
if [ -d "$SRC_AUDIT" ]; then
    mkdir -p "$BASE/audit"
    rsync -a --delete "$SRC_AUDIT" "$BASE/audit/"
    echo "✅ audit: $SRC_AUDIT → $BASE/audit/"
else
    echo "⚠️ audit: 无 scripts 目录"
fi

echo ""
echo "=== 同步完成 ==="
echo "trading/cron/ 目录结构:"
ls -la "$BASE/" | grep -v README | grep -v "^total"
