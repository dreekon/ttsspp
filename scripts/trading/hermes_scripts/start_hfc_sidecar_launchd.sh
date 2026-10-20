#!/bin/zsh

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
set -euo pipefail

TOKEN='e135f2d8d7f784623999ef376dbd9174'
STATE_DIR="${HERMES_FEISHU_CARD_STATE_DIR:-${HOME}/.hermes_feishu_card}"
mkdir -p "${STATE_DIR}"
PIDFILE="${STATE_DIR}/sidecar.pid"
TMPFILE="${PIDFILE}.tmp.$$"

printf '{"manager": "detached", "pid": %d, "token": "%s"}\n' "$$" "${TOKEN}" > "${TMPFILE}"
chmod 600 "${TMPFILE}"
mv "${TMPFILE}" "${PIDFILE}"

exec ${TSP_HOME}/scripts/trading/logs/hermes-agent/.hermes/bin/hermes --run-module hermes_feishu_card.runner \
  --config ${TSP_HOME}/scripts/trading/logs/config.yaml \
  --env-file ${TSP_HOME}/scripts/trading/logs/.env \
  --hermes-dir ${TSP_HOME}/scripts/trading/logs/hermes-agent \
  --token "${TOKEN}"
