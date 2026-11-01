#!/usr/bin/env bash
# 安装 / 卸载「TSP 日志轮转」用户级 LaunchAgent (每天 06:10)。
#
# 为什么是用户级 LaunchAgent 而不是 /etc/newsyslog.d
# ------------------------------------------------
# 本机沙箱拿不到 sudo, /etc/newsyslog.d/ 写不进去。而轮转日志只需要对
# ~/projects/tsp/data 有读写权限 —— 用当前用户的 LaunchAgent 完全够, 且
# 不污染系统配置、随时可卸。
#
# 本脚本只**生成并 bootstrap** plist, 不会立刻跑轮转。首次安装后想马上见效,
# 手工执行一次 (见 docs/ops-log-rotation.md):
#     bash scripts/ops/rotate_logs.sh
#
# 用法
# ----
#   bash scripts/ops/install-log-rotation.sh              # 安装/更新
#   bash scripts/ops/install-log-rotation.sh --dry-run    # 只打印 plist, 不落盘不 bootstrap
#   bash scripts/ops/install-log-rotation.sh --uninstall  # 卸载
#   bash scripts/ops/install-log-rotation.sh --status     # 查看是否已加载
set -uo pipefail

LABEL="com.tsp.rotate-logs"
REPO="${TSP_REPO:-/Users/admin/projects/tsp}"
ROTATE_SH="$REPO/scripts/ops/rotate_logs.sh"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_DIR="$REPO/data/logs"
LAUNCH_LOG="$LOG_DIR/rotate_logs.launchd.log"

HOUR="${ROTATE_HOUR:-6}"
MINUTE="${ROTATE_MINUTE:-10}"

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }

uid_of() { id -u; }

cmd_status() {
  local target="gui/$(uid_of)/$LABEL"
  if launchctl print "$target" >/dev/null 2>&1; then
    log "已加载: $target"
    launchctl print "$target" | grep -Ei 'state|program|last exit|run interval|path =' | head -12
  else
    log "未加载: $target"
    [ -f "$PLIST" ] && log "(但 plist 存在: $PLIST)"
  fi
}

cmd_uninstall() {
  local target="gui/$(uid_of)/$LABEL"
  if launchctl print "$target" >/dev/null 2>&1; then
    launchctl bootout "$target" 2>/dev/null || launchctl bootout "gui/$(uid_of)" "$PLIST" 2>/dev/null || true
    log "已 bootout: $target"
  else
    log "未加载, 无需 bootout: $target"
  fi
  if [ -f "$PLIST" ]; then
    rm -f "$PLIST"
    log "已删除 plist: $PLIST"
  else
    log "plist 本就不存在: $PLIST"
  fi
  log "卸载完成。归档文件仍在 $REPO/data/archive/ , 需要的话手工删除。"
}

render_plist() {
  cat <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>

  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$ROTATE_SH</string>
  </array>

  <!-- 每天 $HOUR:$MINUTE 跑一次。选 06:10 是因为: 盘后任务 (19:00 管道 /
       22:21 新闻采集 / 22:30 聚合) 与凌晨备份都已完成, 白班还没开始,
       此刻清空日志不会截断任何正在进行的排障。 -->
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>$HOUR</integer>
    <key>Minute</key><integer>$MINUTE</integer>
  </dict>

  <!-- 开机/登录时不立刻跑, 避免与手工触发叠加 -->
  <key>RunAtLoad</key>
  <false/>

  <!-- launchd 默认 PATH 很窄, 显式给出 gzip / truncate / date 所在目录 -->
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>TSP_REPO</key>
    <string>$REPO</string>
  </dict>

  <key>StandardOutPath</key>
  <string>$LAUNCH_LOG</string>
  <key>StandardErrorPath</key>
  <string>$LAUNCH_LOG</string>

  <key>ProcessType</key>
  <string>Background</string>
  <key>LowPriorityIO</key>
  <true/>
</dict>
</plist>
PLIST_EOF
}

cmd_install() {
  local dry="${1:-0}"

  [ -f "$ROTATE_SH" ] || die "找不到轮转脚本: $ROTATE_SH"
  [ -x "$ROTATE_SH" ] || log "提示: $ROTATE_SH 没有执行位, 安装时会自动 chmod +x"

  if [ "$dry" = "1" ]; then
    log "=== [dry-run] 将写入: $PLIST ==="
    render_plist
    log "=== [dry-run] 不会落盘, 不会 bootstrap ==="
    return 0
  fi

  chmod +x "$ROTATE_SH" 2>/dev/null || true
  mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"

  render_plist > "$PLIST" || die "写 plist 失败: $PLIST"
  log "已写入 plist: $PLIST"

  # 先用 plutil 校验语法, 免得把坏 plist 交给 launchd
  if command -v plutil >/dev/null 2>&1; then
    if ! plutil -lint "$PLIST" >/dev/null 2>&1; then
      die "plist 语法校验失败, 请检查 $PLIST"
    fi
    log "plutil -lint 通过"
  fi

  local target="gui/$(uid_of)/$LABEL"
  # 幂等: 已加载先 bootout 再 bootstrap (launchctl bootstrap 对已存在的 label 会报错)
  if launchctl print "$target" >/dev/null 2>&1; then
    launchctl bootout "$target" 2>/dev/null || true
    log "已 bootout 旧实例"
  fi

  # 注意: 这里必须留下 stderr 并**事后校验** launchctl print。
  # 曾经的写法是 `launchctl bootstrap ... 2>/dev/null; 否则 launchctl load -w`，
  # 但 `launchctl load -w` 在失败时也返回 0（只把 "Load failed: 5: Input/output
  # error" 打到 stderr），于是 `||` 兜底形同虚设，脚本会无条件打印「已 bootstrap」
  # 而实际什么都没加载 —— 2026-11-01 就是这样被误导了一轮。
  local boot_err=""
  if ! boot_err=$(launchctl bootstrap "gui/$(uid_of)" "$PLIST" 2>&1); then
    # 老写法兜底 (旧版 macOS)。同样留 stderr, 不拿它的退出码当判据。
    boot_err="${boot_err}"$'\n'"$(launchctl load -w "$PLIST" 2>&1 || true)"
  fi

  if ! launchctl print "$target" >/dev/null 2>&1; then
    printf 'ERROR: LaunchAgent 未能加载 —— %s 不存在\n\n' "$target" >&2
    printf 'launchctl 输出:\n%s\n\n' "${boot_err:-（无输出）}" >&2
    cat >&2 <<'HINT_EOF'
本机已知问题: 凡由沙箱内进程写出的文件都会带不可移除的 com.apple.provenance
扩展属性，launchd 拒绝加载这类 plist（连 /tmp 下的最小 plist 也报同样的
"Bootstrap failed: 5: Input/output error"）。plist 本身是合法的，plutil 也通过。

当前可用替代（本仓库已采用）: Hermes cron
    ~/.local/bin/hermes cron list | grep -A4 e3a5353b069b
    ~/.local/bin/hermes cron run  e3a5353b069b     # 立刻跑一次
详见 docs/ops-log-rotation.md 第四节。

plist 已写在上面路径, 若日后该限制解除可直接:
    launchctl bootstrap gui/$(id -u) <plist>
HINT_EOF
    exit 1
  fi

  log "已 bootstrap 并校验在册: $target"
  log ""
  log "已安装, 每天 $HOUR:$MINUTE 自动轮转。"
  log "立刻见效请手工跑一次 (首次建议先 dry-run):"
  log "    DRY_RUN=1 bash $ROTATE_SH"
  log "    bash $ROTATE_SH"
}

case "${1:-}" in
  --uninstall|-u) cmd_uninstall ;;
  --status|-s)    cmd_status ;;
  --dry-run|-n)   cmd_install 1 ;;
  ""|--install|-i) cmd_install 0 ;;
  -h|--help)      sed -n '2,26p' "$0" ;;
  *)              die "未知参数: $1 (支持 --install/--uninstall/--status/--dry-run/--help)" ;;
esac
