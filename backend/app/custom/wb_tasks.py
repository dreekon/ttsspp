"""WorkBuddy 定时任务报告 — 后端扩展 (L2)。

接收 agent 推送的任务报告 (POST) 并提供看板查询 (GET)。作为二开扩展由
app/extensions/loader 自动发现并注册, 不修改 app/main.py: 删除本文件即整体
卸载, 端点从开放面消失 (test_openapi_contract 会感知)。

认证:
  - POST /api/wb/tasks: WorkBuddy agent 用 Bearer Token (scope=push:wb) 访问,
    由网关中间件 (api_gateway.evaluate) 裁决, 端点内不重复校验。
  - GET /api/wb/tasks: 前端看板页走 UI 密码会话 (cookie), 不经网关 scope 规则。

契约: scope 映射的唯一源是 app/services/api_gateway.py 的规则表。
存储: app/services/wb_task_store.py (JSONL 追加写 + 90 天滚动清理)。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.extensions import BACKEND_EXTENSION_API_VERSION, BackendExtensionRegistrar
from app.services import wb_task_store

EXTENSION_ID = "wbtasks.board"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION

router = APIRouter(prefix="/api/wb/tasks", tags=["wb-tasks"])


def _data_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir


class WbTaskIn(BaseModel):
    task: str = Field(..., min_length=1, max_length=200)
    status: str = Field("ok", pattern="^(ok|fail)$")
    content: str = Field(..., max_length=500_000)
    # 上报方简称; 不填则按 X-Reporter 头 → User-Agent 粗判, 都没有记为 unknown
    author: str | None = Field(None, max_length=32)


def _resolve_author(payload_author: str | None, request: Request) -> str:
    """确定上报方: 显式 author > X-Reporter 头 > User-Agent 首段 > unknown。"""
    if payload_author and payload_author.strip():
        return payload_author.strip().lower()
    header = (request.headers.get("x-reporter") or "").strip()
    if header:
        return header.lower()
    ua = (request.headers.get("user-agent") or "").strip()
    if ua and not ua.startswith(("curl/", "python-requests/", "python-urllib/")):
        # 形如 "tsp-data-report/1.0 (+http://...)" → 取程序名
        token = ua.split()[0].split("/")[0].strip().lower()
        if token:
            return token[:32]
    return "unknown"


@router.post("")
def receive_task(payload: WbTaskIn, request: Request):
    """接收一条定时任务报告 (推送方 = WorkBuddy automation agent)。"""
    task = payload.task.strip()
    if not task:
        raise HTTPException(status_code=400, detail="task 不能为空")
    record = wb_task_store.append(
        _data_dir(request),
        task=task,
        status=payload.status,
        content=payload.content,
        author=_resolve_author(payload.author, request),
    )
    return {"ok": True, "ts": record["ts"], "author": record["author"]}


@router.get("")
def list_tasks(
    request: Request,
    days: int = Query(wb_task_store.MAX_DAYS, ge=1, le=wb_task_store.MAX_DAYS),
    limit: int = Query(500, ge=1, le=2000),
    task: str | None = None,
    status: str | None = None,
):
    """查询任务报告 (时间倒序)。"""
    records, total = wb_task_store.list_recent(
        _data_dir(request), days=days, limit=limit, task=task, status=status,
    )
    return {"tasks": records, "total": total}


def setup(registrar: BackendExtensionRegistrar) -> None:
    registrar.include_router(router)
