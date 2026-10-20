#!/bin/bash
# 系统健康检查 - 调用trading-agents venv
/vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/system_health_check.py "$@"
