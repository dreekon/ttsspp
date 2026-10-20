#!/bin/zsh
set -euo pipefail

TOKEN='e135f2d8d7f784623999ef376dbd9174'
STATE_DIR="${HERMES_FEISHU_CARD_STATE_DIR:-${HOME}/.hermes_feishu_card}"
mkdir -p "${STATE_DIR}"
PIDFILE="${STATE_DIR}/sidecar.pid"
TMPFILE="${PIDFILE}.tmp.$$"

printf '{"manager": "detached", "pid": %d, "token": "%s"}\n' "$$" "${TOKEN}" > "${TMPFILE}"
chmod 600 "${TMPFILE}"
mv "${TMPFILE}" "${PIDFILE}"

exec /vol1/1000/appdata/tsp/scripts/trading/logs/hermes-agent/.hermes/bin/hermes --run-module hermes_feishu_card.runner \
  --config /vol1/1000/appdata/tsp/scripts/trading/logs/config.yaml \
  --env-file /vol1/1000/appdata/tsp/scripts/trading/logs/.env \
  --hermes-dir /vol1/1000/appdata/tsp/scripts/trading/logs/hermes-agent \
  --token "${TOKEN}"
