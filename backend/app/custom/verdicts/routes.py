"""判据账本 REST 端点。

纯手动对账 + 仅页面提示：机器只负责到期判定（按交易日顺延）与三态维护，
不算涨跌、不算胜率、不替用户下结论。

存储生命周期：``init_store(data_dir)`` 在扩展 ``startup`` 阶段调用一次，
把 ``VerdictStore`` 注入模块级单例；路由函数经 ``require_store`` 读取。
未注入时路由返回 503，不留下半注册状态。
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import UTC, date, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.market_time import CN_TZ

from .store import (
    VALID_STATUS,
    VALID_TYPE,
    VerdictStore,
    due_is_overdue,
    effective_due,
    written_is_after_market_lock,
)

logger = logging.getLogger(__name__)

_store: VerdictStore | None = None
_store_lock = threading.Lock()


def init_store(data_dir) -> VerdictStore:
    """注入存储实例（幂等）。由扩展 startup 调用。"""
    global _store
    with _store_lock:
        if _store is None:
            _store = VerdictStore(data_dir)
        return _store


def require_store() -> VerdictStore:
    if _store is None:
        raise HTTPException(503, "判据账本未就绪，请检查后端日志")
    return _store


class VerdictCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str | None = Field(default=None, max_length=32)
    name: str | None = Field(default=None, max_length=120)
    type: str = Field(default="decision_point")
    statement: str = Field(min_length=1, max_length=500)
    direction: str = Field(default="flat")
    threshold: float | None = None
    due: str = Field(min_length=1, max_length=16)
    thesis: str | None = Field(default=None, max_length=2000)


class VerdictResolve(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api/custom/verdicts", tags=["custom-verdicts"])

    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    def _build_is_trading(store: VerdictStore):
        """返回 is_trading(d) 回调；日历不可用时退回「周末非交易日」的近似判定。"""
        from pathlib import Path

        # store.path = <data_dir>/user_data/verdicts.jsonl → parents[1] = <data_dir>
        data_dir = Path(store.path).parents[1]
        try:
            from app.services.trading_calendar import is_trading_day

            def _is_trading(d: date) -> bool:
                res = is_trading_day(d, data_dir)
                return bool(res)  # None（日历无资格）退回 True 保守：按自然日不额外顺延

            return _is_trading
        except ImportError:
            return lambda d: d.weekday() < 5

    def _build_next_trading(store: VerdictStore):
        """返回 next_trading(d) 回调；日历不可用时返回 d 本身（不顺延）。"""
        from pathlib import Path

        data_dir = Path(store.path).parents[1]
        try:
            from app.services.trading_calendar import next_trading_day

            def _next_trading(d: date):
                res = next_trading_day(d, data_dir)
                return res if res is not None else d

            return _next_trading
        except ImportError:
            return lambda d: d

    @router.get("")
    def list_verdicts():
        s = require_store()
        today = datetime.now(CN_TZ).date()
        # 惰性导入交易日历做周末/节假日顺延；日历不可用时退回自然日判定。
        is_trading = _build_is_trading(s)
        next_trading = _build_next_trading(s)
        items = []
        for rec in s.list():
            due = effective_due(rec.get("due", ""), today, is_trading, next_trading)
            overdue, days = due_is_overdue(due, today)
            items.append({
                **rec,
                "effective_due": due,
                "overdue_days": max(days, 0) if overdue else None,
                "is_due": overdue,
            })
        return {"verdicts": items}

    @router.post("")
    def create_verdict(body: VerdictCreate):
        s = require_store()
        if body.type not in VALID_TYPE:
            raise HTTPException(422, f"非法类型: {body.type}")
        if body.direction not in ("up", "down", "flat"):
            raise HTTPException(422, f"非法方向: {body.direction}")
        try:
            date.fromisoformat(body.due)
        except ValueError as exc:
            raise HTTPException(422, "截止日格式应为 YYYY-MM-DD") from exc

        written_at = _now_iso()
        after_lock = written_is_after_market_lock(written_at)
        record = {
            "id": f"v_{uuid.uuid4().hex[:12]}",
            "written_at": written_at,
            "after_market_lock": after_lock,
            "symbol": body.symbol,
            "name": body.name,
            "type": body.type,
            "statement": body.statement,
            "direction": body.direction,
            "threshold": body.threshold,
            "due": body.due,
            "status": "pending",
            "reminded": False,
            "facts": [],
            "facts_source": None,
            "thesis": body.thesis,
            "updated_at": written_at,
        }
        return {"verdict": s.create(record)}

    @router.post("/{verdict_id}/resolve")
    def resolve_verdict(verdict_id: str, body: VerdictResolve):
        s = require_store()
        if body.status not in VALID_STATUS:
            raise HTTPException(422, f"非法状态: {body.status}")
        resolved = s.resolve(verdict_id, body.status, updated_at=_now_iso())
        if resolved is None:
            raise HTTPException(404, "判据不存在")
        return {"verdict": resolved}

    @router.post("/{verdict_id}/remind")
    def remind_verdict(verdict_id: str):
        """到期提醒去重：用户看到到期红点后标记已提醒，同一判据不再重复提示。"""
        s = require_store()
        marked = s.mark_reminded(verdict_id, reminded_at=_now_iso())
        if marked is None:
            raise HTTPException(404, "判据不存在")
        return {"verdict": marked}

    @router.delete("/{verdict_id}")
    def delete_verdict(verdict_id: str):
        s = require_store()
        if not s.delete(verdict_id):
            raise HTTPException(404, "判据不存在")
        return {"ok": True}

    return router
