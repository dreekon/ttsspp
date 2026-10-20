#!/bin/bash
# 早盘净值采集 wrapper → projects/trading/scripts/collect_nav_morning.py (远程StockDB)
exec /vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/collect_nav_morning.py "$@"
