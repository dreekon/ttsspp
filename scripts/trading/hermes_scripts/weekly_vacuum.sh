#!/bin/bash
# 每周VACUUM wrapper → projects/trading/scripts/
exec /vol1/1000/appdata/tsp/scripts/trading/.venv/bin/python3 /vol1/1000/appdata/tsp/scripts/trading/scripts/weekly_vacuum.py "$@"
