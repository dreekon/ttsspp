"""AxData `fund_nav` → S10 溢价页净值（替代 LGDB `基金净值` 读路径）。

为什么单独一层
--------------
S10 溢价 = 现价 / T-1 净值 - 1，净值只依赖「每只基金最新一条」。旧路径是
`data/fund_nav/part.parquet`（09:13 采集脚本双写）本地优先、LGDB 回退；停 LGDB 后
改由 AxData `fund_nav` 表供数，表契约相同（`code/date/nav/acc_nav/source`）。

口径差异（必须显式处理，不能静默透传）
--------------------------------------
AxData `fund_nav.acc_nav` 是**累计净值（元）**；TSP 旧表 `acc_nav` 是**累计净值涨幅
（%）**。两者同名不同义，本模块**不回填** `acc_nav`（置 None），避免把两种口径混进
同一列。溢价页只用 `nav`，不受影响。

日期口径：AxData 查询层把日期归一成 `YYYYMMDD`，而 TSP 侧 `_pick_nav()` 用
`date.fromisoformat()` 判新鲜度，必须转成 `YYYY-MM-DD`，否则每只都会被判「净值日期
已过期」。
"""
from __future__ import annotations

import logging
from typing import Any

from app.plugins.axdata.client import AxDataClient

logger = logging.getLogger(__name__)

TABLE = "fund_nav"
FIELDS = ("code", "date", "nav", "acc_nav", "source")


def _iso_date(value: Any) -> str | None:
    """`20261110` / `2026-11-10` → `2026-11-10`；无法解析返回 None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    digits = text.replace("-", "")
    if len(digits) == 8 and digits.isdigit():
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    return None


def rows_to_latest(rows: list[dict]) -> dict[str, dict]:
    """AxData 原始行 → {code: {date, nav, acc_nav, src}}，每只取最新一条。

    空 `nav` 的行直接丢弃（停牌/未公布时源端可能给 null），否则会把「有日期没净值」
    当成最新一条，覆盖掉上一交易日的有效净值。
    """
    latest: dict[str, tuple[str, dict]] = {}
    for row in rows:
        code = str(row.get("code") or "").strip()
        day = _iso_date(row.get("date"))
        nav = row.get("nav")
        if not code or day is None or nav is None:
            continue
        try:
            nav_value = float(nav)
        except (TypeError, ValueError):
            continue
        if nav_value <= 0:
            continue
        prev = latest.get(code)
        if prev is not None and prev[0] >= day:
            continue
        latest[code] = (
            day,
            {
                "date": day,
                "nav": nav_value,
                "acc_nav": None,
                "src": f"axdata:{row.get('source') or 'unknown'}",
            },
        )
    return {code: item for code, (_, item) in latest.items()}


def load_latest(
    codes: list[str] | tuple[str, ...] | None = None,
    *,
    client: AxDataClient | None = None,
) -> dict[str, dict]:
    """从 AxData `fund_nav` 读每只基金最新净值。

    `codes` 为空表示不限代码（全表）。**调用方应尽量传代码**：全表会随历史累积
    增长，超过 `/v1/query` 单页上限（10 万行）后无日期窗口可分页，只能报错。
    只读已入库数据，不触发采集。
    失败时抛 `AxDataClientError`，由调用方决定是否回退旧路径 —— 不在这里吞错。
    """
    own_client = client is None
    client = client or AxDataClient()
    rows: list[dict] = []
    try:
        filters = {"code": list(codes)} if codes else None
        for page in client.query_paged(
            TABLE,
            fields=list(FIELDS),
            filters=filters,
        ):
            rows.extend(page)
    finally:
        if own_client:
            client.close()

    out = rows_to_latest(rows)
    logger.debug("AxData fund_nav: %d 行 → %d 只基金", len(rows), len(out))
    return out


def load_series(
    code: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    client: AxDataClient | None = None,
) -> list[dict]:
    """读单只基金的历史净值序列（按日期升序）。

    `start_date` / `end_date` 接受 `YYYYMMDD` 或 `YYYY-MM-DD`；不传即全历史
    （`159915` 从 2011-09 成立日至今约 3.6k 行，单次查询 <0.2s）。

    与 `load_latest()` 同一套过滤规则：空/非正 `nav` 丢弃、日期归一成
    `YYYY-MM-DD`、`acc_nav` 置空（AxData 是累计净值元，TSP 旧表是日涨幅%）。
    """
    own_client = client is None
    client = client or AxDataClient()
    rows: list[dict] = []
    try:
        for page in client.query_paged(
            TABLE,
            fields=list(FIELDS),
            filters={"code": code},
            start_date=_vendor_date(start_date),
            end_date=_vendor_date(end_date),
        ):
            rows.extend(page)
    finally:
        if own_client:
            client.close()

    out = []
    for row in rows:
        day = _iso_date(row.get("date"))
        nav = row.get("nav")
        if day is None or nav is None:
            continue
        try:
            nav_value = float(nav)
        except (TypeError, ValueError):
            continue
        if nav_value <= 0:
            continue
        out.append(
            {
                "date": day,
                "nav": nav_value,
                "acc_nav": None,
                "src": f"axdata:{row.get('source') or 'unknown'}",
            }
        )
    out.sort(key=lambda item: item["date"])
    logger.debug("AxData fund_nav %s: %d 行序列", code, len(out))
    return out


def _vendor_date(value: str | None) -> str | None:
    """`YYYY-MM-DD` / `YYYYMMDD` → AxData 入参口径 `YYYYMMDD`。"""
    if not value:
        return None
    digits = str(value).strip().replace("-", "")
    if len(digits) != 8 or not digits.isdigit():
        raise ValueError(f"date must be YYYYMMDD or YYYY-MM-DD, got {value!r}")
    return digits
