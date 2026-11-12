#!/bin/bash
# ETF/LOF 除权因子生成 + enriched 重算（每日盘后，紧跟 daily_pipeline）
#
# 背景（2026-11-12 改写）：
#   数据源已收敛到 axdata。axdata 的 `get_adj_factors` 对 ETF 明确返回空
#   （除权事件源不含基金，实测 510050.SH 返 0 行），`kline_sync` 于是回退
#   TickFlow —— 而 Free 档没有除权权限，46/46 分块全失败。也就是说
#   **axdata-only 之后 ETF 除权因子没有任何调度路径在生产**，盘上 267 行
#   停在 2026-11-06，而日K/ext 已到 11-11，期间 6 只 ETF 的前复权价完全未调整
#   （最大 560020.SH +3.51%）。
#
#   本脚本原先跑 `collect_etf_adj_factor.py`（LGDB 方案 B）。LGDB 已弃用，且该
#   脚本 11-07 起每天在写盘前 `ModuleNotFoundError`（trading venv 无
#   pydantic_settings），连续 4 天失败只留一条 rc=1。现改为 `etf_adj_factor_derive`：
#   它读本地 `kline_etf_daily` + `kline_etf_daily_ext`（都是 axdata 落的），
#   不依赖任何外部源，`--apply` 默认连带重算受影响标的的 enriched。
#
# 幂等：因子按 (symbol, trade_date) 去重、provider 值优先；重算只覆盖因子变化的标的。
# 触发：launchd com.tickflow.tsp.etfadj，每日 19:45（daily_pipeline 19:00 之后）
set -uo pipefail

REPO="/Users/admin/projects/tsp"
PY_BE="$REPO/backend/.venv/bin/python"                 # derive + 重算都需 backend 依赖
LOG="$REPO/scripts/trading/logs/etf_adj_factor_daily.log"

mkdir -p "$(dirname "$LOG")"
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

cd "$REPO" 2>/dev/null || { log "FATAL repo not found: $REPO"; exit 1; }
log "=== start pid=$$ ==="

[ -x "$PY_BE" ] || { log "FATAL python not found: $PY_BE"; exit 1; }

# derive 自己会写 review_needed.json 并重算 enriched，一条命令完成。
# 失败不影响已有因子表（写盘是原子的），也不影响日K主链路。
"$PY_BE" -m app.services.etf_adj_factor_derive --apply >>"$LOG" 2>&1
rc=$?
log "derive rc=$rc"
log "=== done ==="
exit "$rc"
