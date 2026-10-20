"""个股资金流 API — 代理桥 /moneyflow (LGDB 资金流表, 元口径)。"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Query

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/moneyflow", tags=["moneyflow"])

BRIDGE_URL = "http://10.10.10.10:3021/moneyflow"


@router.get("/daily")
def moneyflow_daily(
    symbol: str = Query(..., description="如 600519.SH"),
    days: int = Query(60, ge=1, le=250),
):
    """单股近 N 日资金流序列 (主力/超大/大/中/小单净额, 元)。"""
    try:
        r = httpx.post(BRIDGE_URL, json={"symbols": [symbol], "days": days}, timeout=60.0)
        r.raise_for_status()
        d = r.json()
        rows = d.get("data", [])
        rows.sort(key=lambda x: str(x.get("date", "")))
        return {"symbol": symbol, "rows": rows, "count": len(rows)}
    except Exception as e:  # noqa: BLE001
        logger.warning("moneyflow proxy failed: %s", e)
        return {"symbol": symbol, "rows": [], "count": 0, "error": str(e)}
