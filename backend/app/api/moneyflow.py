"""个股资金流 API — AxData `moneyflow` 表优先，LGDB 桥回退（元口径）。

2026-11-10 起默认读 AxData 本地表（`scripts/moneyflow_sync.py` 每日落盘）；
桥 `/moneyflow` 保留为回退，偏好 `moneyflow_source=lgdb` 可切回。
"""
from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Query

from app.services import axdata_moneyflow, preferences

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/moneyflow", tags=["moneyflow"])

BRIDGE_URL = "http://10.10.10.10:3021/moneyflow"


@router.get("/daily")
def moneyflow_daily(
    symbol: str = Query(..., description="如 600519.SH"),
    days: int = Query(60, ge=1, le=250),
):
    """单股近 N 日资金流序列 (主力/超大/大/中/小单净额, 元)。"""
    source = preferences.get_moneyflow_source()
    if source == "axdata":
        try:
            rows = axdata_moneyflow.load_daily(symbol, days=days)
        except Exception as e:  # noqa: BLE001
            logger.warning("AxData moneyflow 读取失败 (回退 LGDB 桥): %s", e)
            rows = []
        if rows:
            return {"symbol": symbol, "rows": rows, "count": len(rows), "source": "axdata"}
        logger.warning("AxData moneyflow 为空 (%s), 回退 LGDB 桥", symbol)
    try:
        r = httpx.post(BRIDGE_URL, json={"symbols": [symbol], "days": days}, timeout=60.0)
        r.raise_for_status()
        d = r.json()
        rows = d.get("data", [])
        rows.sort(key=lambda x: str(x.get("date", "")))
        return {"symbol": symbol, "rows": rows, "count": len(rows), "source": "lgdb"}
    except Exception as e:  # noqa: BLE001
        logger.warning("moneyflow proxy failed: %s", e)
        return {"symbol": symbol, "rows": [], "count": 0, "error": str(e)}
