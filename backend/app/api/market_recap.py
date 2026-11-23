"""AI 大盘复盘 API — 流式复盘 + 报告持久化 + 龙虎榜 + 盘前风向标。

路由前缀: /api/market-recap

端点:
  POST /analyze                AI 流式大盘复盘(NDJSON)
  GET  /reports                历史复盘列表(kind=day|week 过滤)
  GET  /reviews                历史复盘列表(别名, 新前端用这个)
  GET  /reviews/{report_id}    单条复盘详情
  POST /reports                保存一条复盘报告
  DELETE /reports/{report_id}  删除一条复盘报告
  GET  /dragon-tiger           龙虎榜三榜 (fuyao 专有, 历史按日缓存)
  GET  /auction-benchmark      盘前风向标 (fuyao 专有, 含当日/次日真实收益)
"""
from __future__ import annotations

import logging
from datetime import date as date_cls

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.services import auction_benchmark, dragon_tiger, market_recap_reports, preferences
from app.services.market_recap import recap_market_stream
from app.services.ndjson_heartbeat import with_heartbeat

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/market-recap", tags=["market-recap"])


class AnalyzeRequest(BaseModel):
    """AI 大盘复盘请求。"""
    as_of: str | None = None  # 可选:复盘日期(YYYY-MM-DD),缺省取最新有数据日
    focus: str = ""           # 可选:用户追加的复盘关注点


@router.get("/dragon-tiger")
def get_dragon_tiger(
    request: Request,
    date: str | None = Query(default=None, description="复盘目标日 YYYY-MM-DD, 缺省取最近已发布交易日"),
):
    """龙虎榜三榜 (全部/机构/游资)。fuyao 专有, 未配置时 state=source_unavailable。

    非交易日/当日未发布由服务层自动回退到上一交易日 (state=fallback_prev)。
    """
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}")
    return dragon_tiger.get_dragon_tiger(
        request.app.state.repo.store.data_dir, target
    )


@router.get("/auction-benchmark")
def get_auction_benchmark(
    request: Request,
    date: str | None = Query(default=None, description="复盘目标日 YYYY-MM-DD, 缺省取最近交易日"),
):
    """盘前风向标 (同花顺竞价筛选名单 + 当日/次日真实收益)。

    fuyao 专有, 未配置时 state=source_unavailable; 非交易日由服务层自动回退。
    """
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError:
            raise HTTPException(400, f"date 格式应为 YYYY-MM-DD, 收到: {date}")
    return auction_benchmark.get_auction_benchmark(
        request.app.state.repo.store.data_dir, target
    )


@router.post("/analyze")
async def analyze_market(request: Request, req: AnalyzeRequest):
    """AI 大盘复盘 — NDJSON 流式返回。

    装配市场总览(指数/涨跌/连板/封板/板块/情绪雷达)→ 复盘提示词 →
    流式调用 LLM → 逐 chunk 以 NDJSON 推给前端(每行一个 JSON)。

    协议:
      {"type":"meta","as_of","emotion_score","emotion_label","summary"}
      {"type":"delta","content":"..."}
      {"type":"error","message":"..."}
      {"type":"done"}
    """
    from datetime import date as date_cls

    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    depth_service = getattr(request.app.state, "depth_service", None)

    as_of = None
    if req.as_of:
        try:
            as_of = date_cls.fromisoformat(req.as_of)
        except ValueError:
            raise HTTPException(400, f"as_of 格式应为 YYYY-MM-DD,收到: {req.as_of}")

    # S10 快照由 API 层算好递进服务层(服务层不得反向 import app.api)
    try:
        from app.api.s10_premium import build_premium_snapshot

        s10_snapshot = build_premium_snapshot(quote_service)
    except Exception as e:  # noqa: BLE001
        logger.warning("S10 快照装配失败: %s", e)
        s10_snapshot = None

    async def stream_gen():
        async for chunk in with_heartbeat(
            recap_market_stream(repo, quote_service, depth_service, as_of, req.focus,
                                s10=s10_snapshot),
        ):
            yield chunk + "\n"

    return StreamingResponse(
        stream_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ================================================================
# 报告 CRUD(历史复盘持久化)
# ================================================================

class SaveReportRequest(BaseModel):
    """保存一条 AI 大盘复盘报告。"""
    as_of: str
    focus: str = ""
    content: str
    summary: str = ""
    emotion_score: int | None = None
    emotion_label: str = ""
    push: bool = False  # 是否显式外发推送(manual 模式下需显式传 true)


@router.get("/reports")
def list_reports(request: Request, kind: str | None = Query(default=None)):
    """获取历史复盘(按时间降序, 后端已裁剪到上限)。

    kind: day=日复盘 / week=周复盘; 缺省返回全部(旧记录无 kind 字段, 按日复盘计)。
    """
    if kind not in (None, "day", "week"):
        raise HTTPException(400, f"kind 只接受 day/week, 收到: {kind}")
    return {"reports": market_recap_reports.list_reports(kind)}


@router.get("/reviews")
def list_reviews(request: Request, kind: str | None = Query(default=None)):
    """历史复盘列表(日 + 周统一出口)。仅返回列表摘要字段, 正文另取详情。"""
    if kind not in (None, "day", "week"):
        raise HTTPException(400, f"kind 只接受 day/week, 收到: {kind}")
    rows = market_recap_reports.list_reports(kind)
    return {"reviews": [_review_brief(r) for r in rows]}


@router.get("/reviews/{report_id}")
def get_review(request: Request, report_id: str):
    """单条复盘详情(含正文与数据日期)。"""
    rep = market_recap_reports.get_report(report_id)
    if not rep:
        raise HTTPException(404, f"复盘不存在: {report_id}")
    return rep


def _review_brief(r: dict) -> dict:
    """列表摘要: 不带正文(正文可达数 KB, 列表里用不到)。"""
    return {
        "id": r.get("id"),
        "kind": r.get("kind") or "day",
        "as_of": r.get("as_of"),
        "baseline_as_of": r.get("baseline_as_of") or r.get("as_of"),
        "range": r.get("range"),
        "summary": r.get("summary", ""),
        "emotion_score": r.get("emotion_score"),
        "emotion_label": r.get("emotion_label"),
        "data_dates": r.get("data_dates"),
        "created_at": r.get("created_at"),
    }


@router.post("/reports")
def save_report(request: Request, req: SaveReportRequest):
    """保存一条复盘报告。req.push=True 或 review_push_mode=auto 时才推送到外部渠道。"""
    report = market_recap_reports.save_report({
        "kind": "day",
        "as_of": req.as_of,
        "focus": req.focus,
        "content": req.content,
        "summary": req.summary,
        "emotion_score": req.emotion_score,
        "emotion_label": req.emotion_label,
    })
    # 推送门控: manual 模式需显式 push=True; auto 模式保持归档即推。
    # 内部 try/except 静默降级, 不影响归档返回值。
    if req.push or preferences.get_review_push_mode() == "auto":
        from app.jobs.daily_pipeline import _maybe_push_review
        _maybe_push_review(req.content, {
            "as_of": req.as_of,
            "emotion_label": req.emotion_label,
        })
    return {"ok": True, "report": report}


@router.delete("/reports/{report_id}")
def delete_report(request: Request, report_id: str):
    """删除一条复盘报告。"""
    ok = market_recap_reports.delete_report(report_id)
    return {"ok": ok}
