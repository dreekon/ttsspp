#!/bin/bash
# 午间扫描 wrapper → projects/trading/scripts/
exec /vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/midday_scan.py "$@"
