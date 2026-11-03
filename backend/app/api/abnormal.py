"""异动监控 API — 竞价/盘中/偏移三类异动。

- /intraday: 盘中量价信号聚合 (enriched 当日信号列, 零新增采集)
- /overview: 偏移异动边缘总览 (交易所异动规则口径的接近度)

两类异动行都按 symbol 附带同花顺行业/概念归属 (扩展数据 ext_hy_ths / ext_gn_ths),
仅作展示与筛选标签, 不参与异动规则计算; 扩展数据未配置或为空时字段返回 null。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from app.services.abnormal_moves import build_intraday, build_overview

router = APIRouter(prefix="/api/abnormal", tags=["abnormal"])

# 归属标签的扩展列 (configId.fieldName): 与选股/告警走同一套加载与 mtime 缓存
_EXT_INDUSTRY_KEY = "ext_hy_ths__所属同花顺行业"
_EXT_CONCEPT_KEY = "ext_gn_ths__所属概念"
_EXT_COLUMNS = "ext_hy_ths.所属同花顺行业,ext_gn_ths.所属概念"


def _ext_label_maps(repo: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (行业映射, 概念映射), 各自为 {symbol: 标签值}。

    复用选股侧的扩展列加载 (按 parquet 文件 mtime 签名 memoize), 不重复实现一套
    读盘/映射逻辑。扩展数据缺失或加载失败时返回空映射 — 归属只是展示增强,
    不能让异动列表本身不可用。
    """
    try:
        from app.api.screener import _load_ext_value_maps

        maps = _load_ext_value_maps(repo, _EXT_COLUMNS)
    except Exception:  # noqa: BLE001 — 扩展列加载是展示增强, 任何失败都不得让异动列表不可用
        return {}, {}
    return maps.get(_EXT_INDUSTRY_KEY) or {}, maps.get(_EXT_CONCEPT_KEY) or {}


def _with_ext_labels(rows: list[dict[str, Any]], repo: Any) -> list[dict[str, Any]]:
    """为异动行附加 industry / concepts 归属字段 (缺归属时为 null)。"""
    industry_map, concept_map = _ext_label_maps(repo)
    if not rows:
        return rows
    return [
        {
            **row,
            "industry": industry_map.get(str(row.get("symbol") or "")),
            "concepts": concept_map.get(str(row.get("symbol") or "")),
        }
        for row in rows
    ]


@router.get("/intraday")
def abnormal_intraday(
    request: Request,
    limit: int = Query(500, ge=1, le=2000),
):
    """盘中异动: 涨停/炸板/跌停翘板/跌停/新高/新低/放量 信号命中行。"""
    repo = request.app.state.repo
    payload = build_intraday(repo, limit=limit)
    return {**payload, "rows": _with_ext_labels(payload["rows"], repo)}


@router.get("/overview")
def abnormal_overview(
    request: Request,
    min_closeness: float = Query(0.5, ge=0.0, le=1.0),
    limit: int = Query(200, ge=1, le=1000),
):
    """异动边缘总览: 规则表 + 各窗口实时偏离 + 接近度排序。

    min_closeness: 0.5=观察 / 0.7=边缘 / 1.0=已触发。
    """
    repo = request.app.state.repo
    quote_service = getattr(request.app.state, "quote_service", None)
    payload = build_overview(repo, quote_service, min_closeness=min_closeness, limit=limit)
    return {**payload, "rows": _with_ext_labels(payload["rows"], repo)}


@router.get("/auction")
def abnormal_auction(
    request: Request,
    date: str | None = Query(None, description="目标日期 YYYY-MM-DD, 缺省取最近一张"),
):
    """竞价异动: 09:25 竞价快照 + 全市场高开分布 + 异动筛选命中。

    数据来自本地 `data/auction_snapshot/date=*.json` (每交易日一张)。
    竞价明细无历史接口, 快照只能当日 9:25-9:30 采集, 缺失的日期无法回补 —
    接口对无快照的日期如实返回 state=no_data 并说明原因, 不现抓充数。
    """
    from datetime import date as date_cls

    from app.services import auction_snapshot

    data_dir = request.app.state.repo.store.data_dir
    target = None
    if date:
        try:
            target = date_cls.fromisoformat(date)
        except ValueError:
            return {"state": "no_data", "reason": f"日期格式错误: {date}"}
    payload = auction_snapshot.get_latest(data_dir, target)
    if payload.get("state") != "ok":
        return payload
    # 命中行与 top 行补行业/概念归属 (与 /intraday、/overview 同一套)
    repo = request.app.state.repo
    for key in ("top", "hits"):
        if payload.get(key):
            payload[key] = _with_ext_labels(payload[key], repo)
    return payload


@router.get("/auction/snapshots")
def abnormal_auction_snapshots(request: Request):
    """已落盘的竞价快照日期清单 (供前端选择历史日)。"""
    from app.services import auction_snapshot

    data_dir = request.app.state.repo.store.data_dir
    days = auction_snapshot.list_snapshots(data_dir)
    return {
        "count": len(days),
        "dates": [d.isoformat() for d in days],
    }
