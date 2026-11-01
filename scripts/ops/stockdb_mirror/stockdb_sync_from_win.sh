#!/bin/bash
# stockdb 数据从 Windows(.15) 增量同步到 NAS
# 用法: stockdb_sync_from_win.sh [--dry-run] [--shard data1]
set -uo pipefail

SRC="http://10.10.10.15:8000"
DEST="/vol1/1000/appdata/stockdb"
STAGE="$DEST/.staging"
LOG="$DEST/sync_from_win.log"
LOCK="/tmp/stockdb_sync_from_win.lock"
DRY=0
SHARD=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --shard) SHARD="$2"; shift ;;
    *) echo "unknown arg: $1"; exit 2 ;;
  esac
  shift
done

mkdir -p "$DEST"
exec 9>"$LOCK"
if ! flock -n 9; then echo "[$(date '+%F %T')] another sync is running" >>"$LOG"; exit 0; fi

log() { echo "[$(date '+%F %T')] $*" | tee -a "$LOG"; }

log "===== sync start (dry=$DRY shard=${SHARD:-all}) ====="

# 1. 取 manifest（Windows 生成的是 CRLF，必须剥掉 \r）
MAN="$DEST/.manifest.remote.txt"
if ! curl -sf --max-time 120 "$SRC/manifest.txt" -o "$MAN.raw"; then
  log "FATAL: cannot fetch manifest from $SRC"; exit 1
fi
tr -d '\r' <"$MAN.raw" >"$MAN"
rm -f "$MAN.raw"

# 2. 一次性读进数组，彻底避开 while-read 与子命令抢 stdin 的老坑
mapfile -t LINES <"$MAN"
log "manifest lines: ${#LINES[@]}"

# 3. 过滤分片 + 统计
entries=()
for line in "${LINES[@]}"; do
  [ -z "$line" ] && continue
  set -- $line
  sha="$1"; size="$2"; rel="$3"
  [ -z "${rel:-}" ] && continue
  if [ -n "$SHARD" ]; then
    case "$rel" in "$SHARD"/*) ;; *) continue ;; esac
  fi
  entries+=("$sha $size $rel")
done
n=${#entries[@]}
log "entries to check: $n"
[ "$n" -eq 0 ] && { log "nothing to do"; exit 0; }

need=0; need_bytes=0; ok_n=0
for e in "${entries[@]}"; do
  set -- $e
  size="$2"; rel="$3"
  f="$DEST/$rel"
  if [ -f "$f" ] && [ "$(stat -c%s "$f" 2>/dev/null)" = "$size" ]; then
    ok_n=$((ok_n+1))
  else
    need=$((need+1)); need_bytes=$((need_bytes+size))
  fi
done
log "already ok: $ok_n / $n ; need download: $need ($(awk -v b=$need_bytes 'BEGIN{printf "%.2f", b/1024/1024/1024}') GB)"

if [ "$DRY" = "1" ]; then log "dry-run: exit"; exit 0; fi
[ "$need" -eq 0 ] && { log "nothing to do"; exit 0; }

# 4. 停本机 stockdb（用 -x 精确匹配，绝不能用 -f <路径>，那会杀掉脚本自身）
STOPPED=0
if pgrep -x stockdb >/dev/null 2>&1; then
  log "stopping local stockdb"; pkill -x stockdb; sleep 3; STOPPED=1
else
  log "local stockdb not running, skip stop"
fi

# 5. 下载（失败不中断，最后统一判）
mkdir -p "$STAGE"
fail=0; done_n=0; fail_list=""
for e in "${entries[@]}"; do
  set -- $e
  sha="$1"; size="$2"; rel="$3"
  f="$DEST/$rel"
  if [ -f "$f" ] && [ "$(stat -c%s "$f" 2>/dev/null)" = "$size" ]; then continue; fi
  mkdir -p "$(dirname "$STAGE/$rel")"
  if ! curl -sf --max-time 600 "$SRC/$rel" -o "$STAGE/$rel.part"; then
    fail=$((fail+1)); fail_list="$fail_list $rel"
    log "  DOWNLOAD FAIL: $rel"; rm -f "$STAGE/$rel.part"; continue
  fi
  got=$(sha256sum "$STAGE/$rel.part" | cut -d' ' -f1)
  if [ "$got" != "$sha" ]; then
    fail=$((fail+1)); fail_list="$fail_list $rel"
    log "  SHA MISMATCH: $rel"; rm -f "$STAGE/$rel.part"; continue
  fi
  mkdir -p "$(dirname "$f")"
  mv -f "$STAGE/$rel.part" "$f"
  done_n=$((done_n+1))
  if [ $((done_n % 100)) -eq 0 ]; then log "  downloaded $done_n / $need"; fi
done
log "download done: $done_n ok, $fail failed"

# 6. 安全门：有任何失败就跳过清理，绝不"下不回来还删干净"
if [ "$fail" -gt 0 ]; then
  log "SKIP cleanup: $fail failures would risk data loss"
  log "failed rels (first 5):$(echo $fail_list | cut -d' ' -f1-5)"
  rm -rf "$STAGE"; rm -f "$MAN"
  log "===== sync done (PARTIAL) ====="
  exit 3
fi

# 7. 清理不在 manifest 里的旧文件（仅在全部成功后）
for e in "${entries[@]}"; do set -- $e; echo "$3"; done | sort >"$STAGE/keep.txt"
find "$DEST" -regextype posix-extended -regex '.*/(data|data[0-9]+)/.*' -type f 2>/dev/null \
  | sed "s|^$DEST/||" | sort >"$STAGE/have.txt"
comm -13 "$STAGE/keep.txt" "$STAGE/have.txt" >"$STAGE/remove.txt"
rm_n=$(wc -l <"$STAGE/remove.txt")
if [ "$rm_n" -gt 0 ]; then
  log "removing $rm_n stale files"
  while IFS= read -r r; do rm -f "$DEST/$r"; done <"$STAGE/remove.txt"
fi
rm -rf "$STAGE"; rm -f "$MAN"

# 8. 起本机 stockdb
if [ "$STOPPED" = "1" ]; then
  log "starting local stockdb"
  ( cd "$DEST" && setsid nohup ./stockdb >>"$DEST/stockdb.run.log" 2>&1 & )
  sleep 3
fi

log "===== sync done ====="
