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
# TradingAgents-astock 每日更新检查
# 有更新时输出摘要（推送通知），无更新则静默
set -euo pipefail

REPO="${TSP_HOME}/scripts/trading-agents"
cd "$REPO"

# 记录更新前的版本
OLD_HEAD=$(git rev-parse HEAD)

# fetch 远程更新
git fetch origin main 2>/dev/null || {
    # fetch 失败，静默退出不报错
    exit 0
}

NEW_HEAD=$(git rev-parse origin/main)

# 无更新判定：origin/main 不含相对本地的任何新提交（即 origin/main 是 HEAD 的祖先）。
# 注意：本地为 fork 且常年领先 origin/main，此时 HEAD != origin/main，
# 但并没有新的上游提交，不能用 HEAD 与 origin/main 是否相等来判断。
NEW_COUNT=$(git rev-list --count "$OLD_HEAD".."$NEW_HEAD")

# 提交列表在此处计算：失败分支也要用它，若放到 pull 之后，
# 在 set -u 下失败分支会因未定义变量而崩溃，告警反而变得完全不可见。
NEW_COMMITS=$(git log --oneline "$OLD_HEAD".."$NEW_HEAD")

if [ "$NEW_COUNT" -eq 0 ]; then
    # 无更新，静默
    exit 0
fi

# 有更新，执行 pull
# 注意：pull 失败不能静默退出，否则与"无更新"完全无法区分，会永久漏报上游更新。
PULL_LOG=$(git pull origin main 2>&1) || {
    cat <<EOF
⚠️ TradingAgents-astock 更新检查异常

上游有 $NEW_COUNT 个新提交待合并，但自动拉取失败（更新未完成，请手动处理）：
$NEW_COMMITS

错误详情:
$PULL_LOG
EOF
    exit 0
}

# 生成更新摘要
LATEST_TAG=$(git log -1 --format="%s (%cr)" "$NEW_HEAD")

cat <<EOF
📦 TradingAgents-astock 更新通知

新增 $NEW_COUNT 个提交，已自动拉取更新：
$NEW_COMMITS

最新: $LATEST_TAG
EOF
