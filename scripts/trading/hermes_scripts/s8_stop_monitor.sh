#!/bin/bash
# 每5分钟 S8持仓止损监控（交易时段 9:30-14:55）
# 触发回撤≥5% → 飞书告警
/usr/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/s8_stop_monitor.py
