"""个股资金流 API — AxData `moneyflow` 表（唯一数据源，元口径）。

2026-11-10 起默认读 AxData 本地表（`scripts/moneyflow_sync.py` 每日落盘）；
2026-11-13 起 LGDB 桥 `/moneyflow` 回退已下线。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from app.services import axdata_moneyflow

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/moneyflow", tags=["moneyflow"])


@router.get("/daily")
def moneyflow_daily(
    symbol: str = Query(..., description="如 600519.SH"),
    days: int = Query(60, ge=1, le=250),
):
    """单股近 N 日资金流序列 (主力/超大/大/中/小单净额, 元)。"""
    try:
        rows = axdata_moneyflow.load_daily(symbol, days=days)
    except Exception as e:  # noqa: BLE001
        logger.warning("AxData moneyflow 读取失败 (%s): %s", symbol, e)
        return {"symbol": symbol, "rows": [], "count": 0, "error": str(e)}
    return {"symbol": symbol, "rows": rows, "count": len(rows), "source": "axdata"}
