#!/usr/bin/env python3
"""
监控coder修复进度。每次运行检查各文件的关键指标：
- holdings_manager.py: add_holding是否写stop_loss
- intraday_alert.py: 是否加stop==0降级
- etf_backtest_engine.py: 是否用了新参数
- daily_review.py: MACD方向是否修正
- midday_scan.py: 日期格式是否修正

有stdout=有变化/完成，无stdout=状态未变（cron不发消息）
"""
import os, subprocess, json, hashlib
from pathlib import Path

STATE_FILE = "/tmp/coder_fix_progress_state.json"

CHECKS = [
    {
        "name": "P0-1 持仓止损裸奔",
        "file": "/home/ubuntu/.hermes/scripts/holdings_manager.py",
        "check": lambda t: "stop_loss" in t and "add_holding" in t and t.count("stop_loss") >= 2,
    },
    {
        "name": "P0-1 盘中降级止损",
        "file": "/home/ubuntu/.hermes/scripts/intraday_alert.py",
        "check": lambda t: ("stop == 0" in t or "stop==0" in t or "not stop" in t or "stop or " in t),
    },
    {
        "name": "P0-2 回测V5_2参数接线",
        "file": "/home/ubuntu/.hermes/skills/trading/trend-swing-trading/scripts/etf_backtest_engine.py",
        "check": lambda t: ("r2_threshold" in t and "params.get" in t and "buy_vol" in t
                            and t.count("stages") >= 2),
    },
    {
        "name": "P0-3 未来函数修复",
        "file": "/home/ubuntu/.hermes/skills/trading/trend-swing-trading/scripts/etf_backtest_engine.py",
        "check": lambda t: ("next_open" in t.lower() or "idx+1" in t or "idx + 1" in t),
    },
    {
        "name": "P0-4 佣金免五",
        "file": "/home/ubuntu/.hermes/skills/trading/trend-swing-trading/scripts/etf_backtest_engine.py",
        "check": lambda t: "max(" in t and (", 5)" in t or ", 5.0)" in t or "* 0.0001, 5" in t),
    },
    {
        "name": "P1-1 MACD方向",
        "file": "/home/ubuntu/projects/trading-agents/scripts/daily_review.py",
        "check": lambda t: ("range(len(closes))" in t and "range(len(closes)-1, -1, -1)" not in t),
    },
    {
        "name": "P1-2 midday日期",
        "file": "/home/ubuntu/.hermes/scripts/midday_scan.py",
        "check": lambda t: "strftime('%Y-%m-%d')" in t and ".replace('-','')" not in t,
    },
    {
        "name": "P1-3 列名volume_ratio",
        "file": "/home/ubuntu/.hermes/scripts/trading_common.py",
        "check": lambda t: "vol_ratio" in t,
    },
]

# 读上次状态
prev = {}
if os.path.exists(STATE_FILE):
    with open(STATE_FILE) as f:
        prev = json.load(f)

current = {}
newly_done = []
still_pending = []

for chk in CHECKS:
    if not os.path.exists(chk["file"]):
        current[chk["name"]] = "文件不存在"
        continue
    with open(chk["file"], encoding="utf-8") as f:
        content = f.read()
    ok = chk["check"](content)
    current[chk["name"]] = "已修" if ok else "未修"
    if ok and prev.get(chk["name"]) != "已修":
        newly_done.append(chk["name"])
    if not ok:
        still_pending.append(chk["name"])

# 保存新状态
with open(STATE_FILE, "w") as f:
    json.dump(current, f, ensure_ascii=False, indent=2)

# 决定是否发消息
done_count = sum(1 for v in current.values() if v == "已修")
total = len(CHECKS)

# 只在两种情况下推送：
# 1. 有新完成项
# 2. 全部完成
if newly_done or (done_count == total and prev.get("_reported_complete") != True):
    print(f"📊 修复进度 {done_count}/{total}")
    print()
    if newly_done:
        print("✅ 本轮新完成：")
        for n in newly_done:
            print(f"  · {n}")
        print()
    if still_pending:
        print("⏳ 还没修：")
        for n in still_pending:
            print(f"  · {n}")
    else:
        print("🎉 全部修复完成！可以启动opencode独立审核了。")
        current["_reported_complete"] = True
        with open(STATE_FILE, "w") as f:
            json.dump(current, f, ensure_ascii=False, indent=2)
