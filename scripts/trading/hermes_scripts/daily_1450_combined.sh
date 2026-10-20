#!/bin/bash
# 14:50 每日收盘信号合并版（S10信号 + 大盘复盘 + 全市场扫描）
# 薄 wrapper → exec 主版（架构规范：~/.hermes/scripts/*.sh 只做转发）
exec /vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/daily_1450_combined.py
