# -*- coding: utf-8 -*-
"""守护式每日同步：交易日收盘后一直重试，直到 ready 信号反映**今天**的同步。

## 为什么要循环

`_daily_sync.bat` 跑一次就结束：编排器若返回 6（上游没东西/不可达），任务失败，
要等到第二天 16:20 才重试。周五晚上失败 → 周一才有数据，中间两天是空的。

## 什么算成功

不看编排器退出码，只看 **sync_ready.json 是不是今天写的**。
make_ready.py 只在 manifest 指纹变化时才写 ready，所以「ready 是今天的」
等价于「今天确实下到了新数据并生成了新 manifest」。

上游没放数据时这一轮不算成功也不算失败 —— 继续等，符合「收盘后一直试」。

## 停止条件（任一满足）

- ready.json 的 iso 是今天            → 成功退出 0
- 超过绝对截止时刻（次日 09:00）        → 失败退出 1
- 达到最大尝试次数 MAX_ATTEMPTS        → 失败退出 1
- 非交易日                             → 跳过退出 0
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

STOCKDB = r"D:\stockdb"
PY = sys.executable
BAT = os.path.join(STOCKDB, "_daily_sync.bat")
GATE = os.path.join(STOCKDB, "sync_gate.py")
READY = os.path.join(STOCKDB, "sync_ready.json")
LOG = os.path.join(STOCKDB, "daily_sync_loop.log")

RETRY_GAP_S = int(os.environ.get("SYNC_RETRY_GAP_S", "1800"))   # 30 分钟
MAX_ATTEMPTS = int(os.environ.get("SYNC_MAX_ATTEMPTS", "10"))
DEADLINE_HOUR = int(os.environ.get("SYNC_DEADLINE_HOUR", "9"))  # 次日 09:00


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def ready_is_today() -> bool:
    """sync_ready.json 是否是今天写的。"""
    if not os.path.exists(READY):
        return False
    try:
        with open(READY, encoding="utf-8") as fh:
            info = json.load(fh)
        iso = str(info.get("iso") or "")
        return iso[:10] == datetime.now().strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return False


def gate_ok() -> bool:
    """交易日闸门。返回 False 表示今天不该同步。"""
    r = subprocess.run([PY, GATE, "--mode", "gate"], capture_output=True, text=True)
    if r.returncode == 3:
        return False
    return True


def deadline_passed(start: datetime) -> bool:
    """是否已越过绝对截止时刻（start 次日 DEADLINE_HOUR 点）。"""
    end = (start + timedelta(days=1)).replace(hour=DEADLINE_HOUR, minute=0, second=0, microsecond=0)
    return datetime.now() >= end


def main() -> int:
    start = datetime.now()
    log("===== daily sync loop start =====")

    if not gate_ok():
        log("non-trading day, nothing to do")
        return 0

    for attempt in range(1, MAX_ATTEMPTS + 1):
        log(f"attempt {attempt}/{MAX_ATTEMPTS}")
        try:
            # 交给 bat 跑完整流程（编排器 → genman → make_ready）
            r = subprocess.run(["cmd", "/c", BAT], capture_output=True, text=True)
            tail = (r.stdout or "")[-400:].replace("\n", " | ")
            log(f"  bat rc={r.returncode} {tail}")
        except Exception as exc:  # noqa: BLE001
            log(f"  bat raised: {exc!r}")

        if ready_is_today():
            log(f"SUCCESS: ready marker is today's (attempt {attempt})")
            return 0

        if deadline_passed(start):
            log("DEADLINE passed without today's ready marker, giving up")
            return 1

        if attempt < MAX_ATTEMPTS:
            log(f"  no today's ready yet, sleep {RETRY_GAP_S}s")
            time.sleep(RETRY_GAP_S)

    log(f"FAILED: {MAX_ATTEMPTS} attempts exhausted, never got today's ready marker")
    return 1


if __name__ == "__main__":
    sys.exit(main())
