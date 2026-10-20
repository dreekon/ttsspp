#!/bin/bash
# 情绪数据采集 wrapper — 调用 venv Python
VENV=/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3
cd /vol1/1000/appdata/tsp/scripts/trading
$VENV scripts/akshare_collect.py "$@"
