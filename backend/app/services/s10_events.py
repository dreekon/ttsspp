"""S10 溢价跨阈值事件账本 — 共享读取原语 (服务层, 供 api/s10_premium 与 services/s10_push 共用)。

设计约束: 服务层不得反向 import API 层 (见 tests/test_layering_no_service_to_api.py),
因此事件文件定位、幂等读事件、以及 warn 态重建都上移到本模块。

事件文件: data/s10_premium_events.jsonl, 每行一个跨阈值事件
  {ts, symbol, code, event: "enter_warn"|"exit_warn", premium_pct, last, nav}
"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

EVENTS_FILENAME = "s10_premium_events.jsonl"


def events_path() -> Path:
    """事件账本路径 (跟随 settings.data_dir, 支持 DATA_DIR 环境变量与桌面版策略)。"""
    return Path(settings.data_dir) / EVENTS_FILENAME


def read_events(today_only: bool = False) -> list[dict]:
    """读取全部事件行; today_only=True 时只返今日 (按 ts 前缀)。坏行跳过不抛。"""
    p = events_path()
    if not p.exists():
        return []
    today = date.today().isoformat()
    out: list[dict] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(ev, dict) or "symbol" not in ev:
                continue
            if today_only and not str(ev.get("ts", "")).startswith(today):
                continue
            out.append(ev)
    except Exception as e:  # noqa: BLE001
        logger.warning("read s10 events failed: %s", e)
        return []
    return out


def load_warn_state(today_only: bool = True) -> dict[str, bool]:
    """从事件账本重建 {symbol: 是否处于 warn 态} (每个 symbol 取最后一条事件方向)。

    today_only=True (默认) 只回放当日事件: 昨日的 enter_warn 不能抑制今日又一次越阈
    提醒, 否则进程重启/跨日后仍在阈值上的标的永远不会再触发推送 (2026-10-19 修复)。
    """
    state: dict[str, bool] = {}
    for ev in read_events(today_only=today_only):
        state[str(ev["symbol"])] = ev.get("event") == "enter_warn"
    return state
