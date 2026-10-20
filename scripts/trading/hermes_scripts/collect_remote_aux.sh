#!/bin/bash
# 远程辅助行情采集 wrapper → projects/trading/scripts/collect_remote_aux.py
exec /vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/collect_remote_aux.py "$@"
