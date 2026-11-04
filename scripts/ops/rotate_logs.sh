#!/usr/bin/env bash
# data/tsp-stderr.log / data/tsp-stdout.log 轮转脚本 (copytruncate 口径)。
#
# 为什么必须 truncate, 不能 mv / rm
# --------------------------------
# 这两个文件不是脚本自己 open 的, 而是 **launchd 把 uvicorn 的 stdout/stderr 重定向
# 过去的** —— 进程启动时拿到的是那个 inode 的 fd, 之后一直往这个 fd 写。
#   * `mv tsp-stderr.log old.log`  → 新文件顶上路径, 但进程的 fd 仍指向旧 inode,
#     于是后续日志继续写进 old.log, 新文件永远是 0 字节 (日志"消失"了)。
#   * `rm tsp-stderr.log`          → 同上, 变成匿名 inode, 还白占磁盘直到进程退出。
#   * `truncate -s 0 tsp-stderr.log` → **就地清空同一个 inode**, 进程 fd 依然有效,
#     下一次写入从偏移 0 开始, 路径不变、inode 不变、服务无感。
# 这就是 logrotate 的 copytruncate 模式。先 `tail | gzip` 把尾部取走, 再就地清空。
#
# 只保留尾部 N 行是有意的取舍
# ---------------------------
# 日志的价值集中在最近一段 (排障看的是"刚才发生了什么"), 而 800MB 全文的价值很低。
# 默认只归档尾部 2000 行。若某次需要**完整取证**(例如要保留 821MB 历史做分析),
# 用 PRESERVE_FULL=1 运行: 整份文件 gzip 归档后再清空。
#
# 用法
# ----
#   bash scripts/ops/rotate_logs.sh              # 正常轮转
#   DRY_RUN=1 bash scripts/ops/rotate_logs.sh    # 只打印将要做什么, 不动文件
#   PRESERVE_FULL=1 bash scripts/ops/rotate_logs.sh   # 整份归档(取证用, 很慢)
#
# 环境变量: TSP_REPO(仓库根) / MAX_MB(阈值) / TAIL_LINES / KEEP(保留份数)
# 由 scripts/ops/install-log-rotation.sh 装成用户级 LaunchAgent, 每天 06:10 跑一次。
set -uo pipefail

REPO="${TSP_REPO:-/Users/admin/projects/tsp}"
DATA_DIR="$REPO/data"
ARCHIVE_DIR="$DATA_DIR/archive"

# 2026-11-04 调参: 原 100MB / 2000 行 → 512MB / 20000 行。
# 起因: 11-01 轮转前日志已涨到 783MB, 而只留尾部 2000 行意味着几个小时的
# 排障记录就被清掉(11-03 查"新闻少跑两轮"时, 相关行已不在)。按最坏
# 100MB/天估算 512MB 够 5 天, 且仍远低于磁盘水位。
MAX_MB="${MAX_MB:-512}"
MAX_BYTES=$(( MAX_MB * 1024 * 1024 ))
TAIL_LINES="${TAIL_LINES:-20000}"
KEEP="${KEEP:-7}"
DRY_RUN="${DRY_RUN:-0}"
PRESERVE_FULL="${PRESERVE_FULL:-0}"

# launchd 的 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin; gzip/truncate 都在其中,
# 但 cron/手工调用时 PATH 可能被改坏, 这里补一条兜底。
PATH="/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export PATH

LOG_TARGETS=(
  "$DATA_DIR/tsp-stderr.log"
  "$DATA_DIR/tsp-stdout.log"
)

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

# 原地清空文件, 保留 inode (见文件头说明)。truncate 缺失时用 shell 重定向,
# 二者语义相同 —— `: > f` 也是就地把该 inode 的长度截为 0, 不是删除重建。
truncate_in_place() {
  local f="$1"
  if command -v truncate >/dev/null 2>&1; then
    truncate -s 0 "$f"
  else
    : > "$f"
  fi
}

# 保留最近 $KEEP 份, 其余删除。按 mtime 倒序, 跳过前 KEEP 个。
prune_archives() {
  local base="$1"
  local -a olds=()
  local f
  while IFS= read -r f; do
    [ -n "$f" ] && olds+=("$f")
  done < <(ls -1t "$ARCHIVE_DIR/$base"-*.log.gz 2>/dev/null | tail -n +$(( KEEP + 1 )))
  if [ "${#olds[@]}" -eq 0 ]; then
    return 0
  fi
  for f in "${olds[@]}"; do
    if [ "$DRY_RUN" = "1" ]; then
      log "  [dry-run] 将删除旧归档: $f"
    else
      rm -f "$f" && log "  删除旧归档: $f"
    fi
  done
}

rotate_one() {
  local f="$1"
  local base size ts out

  if [ ! -f "$f" ]; then
    log "跳过(不存在): $f"
    return 0
  fi

  # 大小用 stat 而非 `wc -c < file`: 后者要通读整个文件, 对 821MB 的日志是
  # 秒级纯 IO 浪费。BSD(macOS) 用 -f%z, GNU 用 -c%s, 两个都试; 都失败才退回 wc。
  size=$(stat -f%z "$f" 2>/dev/null || stat -c%s "$f" 2>/dev/null || wc -c < "$f" 2>/dev/null)
  size=$(printf '%s' "${size:-0}" | tr -d ' ')
  size="${size:-0}"
  base=$(basename "$f")

  if [ "$size" -le "$MAX_BYTES" ]; then
    log "跳过(未超 ${MAX_MB}MB): $base = $(( size / 1024 / 1024 ))MB"
    return 0
  fi

  mkdir -p "$ARCHIVE_DIR"
  ts=$(date '+%Y%m%d-%H%M%S')
  out="$ARCHIVE_DIR/${base}-${ts}.log.gz"

  if [ "$DRY_RUN" = "1" ]; then
    if [ "$PRESERVE_FULL" = "1" ]; then
      log "[dry-run] $base $(( size / 1024 / 1024 ))MB 超阈值 → 将整份 gzip 到 $out, 然后 truncate -s 0"
    else
      log "[dry-run] $base $(( size / 1024 / 1024 ))MB 超阈值 → 将归档尾部 ${TAIL_LINES} 行到 $out, 然后 truncate -s 0"
    fi
    return 0
  fi

  # 先落归档, 成功后才清空 —— 顺序不能反, 否则 gzip 失败就丢日志。
  if [ "$PRESERVE_FULL" = "1" ]; then
    log "归档整份(取证模式): $base $(( size / 1024 / 1024 ))MB → $out"
    if ! gzip -c "$f" > "$out"; then
      rm -f "$out"
      log "!! gzip 失败, 原文件保持不动: $f"
      return 1
    fi
  else
    log "归档尾部 ${TAIL_LINES} 行: $base $(( size / 1024 / 1024 ))MB → $out"
    if ! tail -n "$TAIL_LINES" "$f" | gzip -c > "$out"; then
      rm -f "$out"
      log "!! tail|gzip 失败, 原文件保持不动: $f"
      return 1
    fi
  fi

  # 归档写成功且非空才清空; 空归档说明取数失败, 保留原文件更安全。
  if [ ! -s "$out" ]; then
    rm -f "$out"
    log "!! 归档为空, 保留原文件: $f"
    return 1
  fi

  truncate_in_place "$f"
  log "已就地清空(保留 inode): $base, 归档 $(wc -c < "$out" | tr -d ' ') 字节"
  prune_archives "$base"
  return 0
}

main() {
  log "log rotation 开始 (repo=$REPO, 阈值=${MAX_MB}MB, 保留=${KEEP}份, dry_run=$DRY_RUN, full=$PRESERVE_FULL)"
  local f rc=0
  for f in "${LOG_TARGETS[@]}"; do
    rotate_one "$f" || rc=1
  done
  log "log rotation 结束 (rc=$rc)"
  return "$rc"
}

main "$@"
