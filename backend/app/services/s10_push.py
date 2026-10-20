"""S10 溢价盘中推送 (二期B) — 每 30 分钟检查, 跨阈值事件推 wb_tasks 看板。

- 复用 s10_premium 的池/规则/事件检测 (直接调 API 内部函数, 不走 HTTP)
- 推送通道: POST /api/wb/tasks (wb token: data/user_data 推送链路, 10-14 验证通过)
- 防重复: 同一 symbol 同一交易日的 enter_warn 事件只推一次 (本地去重账本)
"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

import httpx

from app.market_time import in_continuous_session
from app.services import s10_events

logger = logging.getLogger(__name__)

_WB_PUSH_URL = "http://127.0.0.1:8888/api/wb/tasks"
# 数据根目录以 config.settings.data_dir 为准（支持 DATA_DIR 环境变量）。
# 禁止写死 /vol1/... —— 迁机后该卷不存在，token 读不到会让推送静默失效（2026-10-20 修）。
try:
    from app.config import settings as _settings

    _DATA_DIR = Path(_settings.data_dir)
except Exception:  # noqa: BLE001
    _DATA_DIR = Path(__file__).resolve().parents[3] / "data"
_TOKEN_FILE = _DATA_DIR / "user_data" / ".wb_push_token"
# token 备选: 沿用 wb_tasks 已配置的 (api_tokens.json 里 workbuddy-local)
_DEDUP_FILE = _DATA_DIR / "s10_push_sent.json"

PUSH_INTERVAL_MINUTES = 30


def _load_token() -> str | None:
    """读 wb 推送 token (文件优先, 回退 api_tokens 里的明文缓存放置处)。"""
    try:
        if _TOKEN_FILE.exists():
            return _TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def _already_sent(key: str) -> bool:
    try:
        if _DEDUP_FILE.exists():
            sent = set(json.loads(_DEDUP_FILE.read_text()))
            return key in sent
    except Exception:  # noqa: BLE001
        pass
    return False


def _mark_sent(key: str) -> None:
    try:
        sent: set = set()
        if _DEDUP_FILE.exists():
            sent = set(json.loads(_DEDUP_FILE.read_text()))
        sent.add(key)
        # 保留最近 500 条
        if len(sent) > 500:
            sent = set(sorted(sent)[-500:])
        _DEDUP_FILE.write_text(json.dumps(sorted(sent)))
    except Exception as e:  # noqa: BLE001
        logger.warning("mark_sent failed: %s", e)


def push_premium_alerts() -> dict:
    """盘中调用: 检测溢价新事件 → 推 wb_tasks。返回推送摘要。"""
    if not in_continuous_session():
        return {"ok": False, "skipped": "not_in_session"}

    # 读共享事件账本 (原语在 services.s10_events; 事件检测已随 premium 计算落盘, 此处只消费)
    today = date.today().isoformat()
    events = s10_events.read_events(today_only=True)
    if not events:
        return {"ok": True, "pushed": 0}

    token = _load_token()
    pushed = 0
    skipped = 0
    try:
        for ev in events:
            if ev.get("event") != "enter_warn":
                continue  # 只推今日进入告警的事件
            key = f"{today}:{ev['symbol']}"
            if _already_sent(key):
                skipped += 1
                continue
            if not token:
                skipped += 1
                continue
            body = {
                "task": f"S10溢价告警 {ev['code']} +{ev.get('premium_pct')}%",
                "status": "ok",
                "author": "tsp",
                "content": (
                    f"{ev['code']} 溢价 {ev.get('premium_pct')}% 越过 10% 阈值"
                    f" (现价 {ev.get('last')}, T-1净值 {ev.get('nav')})。"
                    f"规则: ⚠️提示+历史胜率(160723:23%/513100:30%), 人工决策。"
                ),
            }
            r = httpx.post(
                _WB_PUSH_URL,
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                json=body, timeout=30.0,
            )
            if r.status_code == 200:
                _mark_sent(key)
                pushed += 1
            else:
                logger.warning("wb push %s failed: %s %s", ev['code'], r.status_code, r.text[:100])
    except Exception as e:  # noqa: BLE001
        logger.warning("push_premium_alerts error: %s", e)

    return {"ok": True, "pushed": pushed, "skipped": skipped}
