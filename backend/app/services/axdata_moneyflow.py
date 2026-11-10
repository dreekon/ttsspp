"""AxData `moneyflow` → 个股资金流面板（替代 LGDB 桥 `/moneyflow`）。

口径
----
AxData 表字段与旧桥返回值同义：`main_net` 等金额单位为**元**，`trade_date` 为
`YYYYMMDD`。面板只消费 `date` + `main_net`，其余字段原样保留，避免以后加图再迁一次。

代码归一：面板传 TSP symbol（`600519.SH`），表里 `symbol` 是裸码、`instrument_id`
是带后缀的 AxData 代码。两者都试，命中即返回；不能只按一个字段过滤，否则北交所
（源端后缀可能是 `.SH`）和裸码调用会漏。
"""
from __future__ import annotations

import logging
from typing import Any

from app.plugins.axdata.client import AxDataClient
from app.services.symbol_codec import bare_code

logger = logging.getLogger(__name__)

TABLE = "moneyflow"
FIELDS = (
    "instrument_id",
    "symbol",
    "trade_date",
    "main_net",
    "jumbo_net",
    "big_net",
    "mid_net",
    "small_net",
    "main_net_pct",
    "jumbo_net_pct",
    "big_net_pct",
    "mid_net_pct",
    "small_net_pct",
    "close",
    "change_pct",
    "source",
)


def _iso_date(value: Any) -> str | None:
    """`20261110` / `2026-11-10` → `2026-11-10`。"""
    if value is None:
        return None
    digits = str(value).strip().replace("-", "")
    if len(digits) == 8 and digits.isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    return None


def _to_row(row: dict) -> dict:
    """AxData 行 → 旧桥行形状（`date` 用横线格式，金额单位不变）。"""
    return {
        "date": _iso_date(row.get("trade_date")),
        "symbol": row.get("symbol") or row.get("instrument_id"),
        "main_net": row.get("main_net"),
        "jumbo_net": row.get("jumbo_net"),
        "big_net": row.get("big_net"),
        "mid_net": row.get("mid_net"),
        "small_net": row.get("small_net"),
        "main_net_pct": row.get("main_net_pct"),
        "jumbo_net_pct": row.get("jumbo_net_pct"),
        "big_net_pct": row.get("big_net_pct"),
        "mid_net_pct": row.get("mid_net_pct"),
        "small_net_pct": row.get("small_net_pct"),
        "close": row.get("close"),
        "change_pct": row.get("change_pct"),
        "source": row.get("source"),
    }


def load_daily(
    symbol: str,
    *,
    days: int = 60,
    client: AxDataClient | None = None,
) -> list[dict]:
    """读单只股票近 N 日资金流（按日期升序）。

    `days` 是**行数上限**而非自然日窗口：与旧桥语义一致（桥按交易日截断）。
    AxData 查询没有 order/limit-by-group，先取全历史再截尾部 —— 单只股票全历史
    约 1.5k 行，代价可接受；若以后放量再改成按日期窗口。
    """
    own_client = client is None
    client = client or AxDataClient()
    bare = bare_code(symbol)
    rows: list[dict] = []
    try:
        filters: dict[str, Any] = {"symbol": bare}
        for page in client.query_paged(TABLE, fields=list(FIELDS), filters=filters):
            rows.extend(page)
        if not rows and bare:
            # 维表里 symbol 可能为空（历史行），再按带后缀的 instrument_id 试一次。
            for page in client.query_paged(
                TABLE, fields=list(FIELDS), filters={"instrument_id": symbol.strip().upper()}
            ):
                rows.extend(page)
    finally:
        if own_client:
            client.close()

    out = [_to_row(row) for row in rows if _iso_date(row.get("trade_date"))]
    out.sort(key=lambda row: row["date"])
    if days > 0:
        out = out[-days:]
    logger.debug("AxData moneyflow %s: %d 行", symbol, len(out))
    return out
