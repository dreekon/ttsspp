"""/api/trades — 交易流水（本地 `data/user_trades/part.parquet`）。

数据来源: `scripts/trading/scripts/import_trades.py` 把同花顺导出的历史成交
Excel 写成本地 parquet（主键 `(date, seq)`）。个人账目属于私有数据，不进行情
数据平台，因此这里只读本地文件、不接任何远端数据源。
本模块只读，不提供写入端点 —— 导入走脚本，避免误操作改坏账目。

## 表结构（15 字段）

    date / trade_date   成交(交收)日 YYYY-MM-DD
    code / name         证券代码 / 名称（资金类流水 code=CASH）
    action              证券买入 / 证券卖出 / 红利入账 / 利息归本 / 银行转证券 …
    qty / price         成交数量 / 均价
    amount              成交金额
    fee                 手续费合计（佣金 + 印花税 + 过户费 + 其他杂费）
    cash_balance        资金余额
    position_balance    股票余额
    market / source / updated_at
    seq                 合同编号；无合同号的流水用 AUTO-… 合成稳定键

## 为什么只读本地

读侧原先走远端 KV 库，其 keys/vals 是全库前缀扫描（库内约 2000 万 key），
实测单次查询 45~75 秒，且每日 18:00 同步期间服务停机 15+ 分钟。本地 parquet
是导入脚本每次原子替换落盘的完整副本，毫秒级可读；文件缺失/损坏时返回空表
并给出明确错误，不静默换源。
"""
from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query

from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/trades", tags=["trades"])

# 资金类流水（无证券代码）的占位 code
CASH_CODE = "CASH"

# 操作名。历史成交导出用「买入/卖出」，交割单用「证券买入/证券卖出」，
# 两版共存过一段时间，故两种写法都要认。
BUY_ACTIONS = ("买入", "证券买入")
SELL_ACTIONS = ("卖出", "证券卖出")
TRADE_ACTIONS = BUY_ACTIONS + SELL_ACTIONS + ("通用回购逆回", "通用回购逆回购")


def _local_parquet() -> Path:
    """本地交易流水表（单文件全历史）。跟随 `settings.data_dir`，支持 DATA_DIR 覆盖。"""
    return Path(settings.data_dir) / "user_trades" / "part.parquet"


def _load_local() -> list[dict]:
    """读本地 parquet。文件不存在/损坏返回 []（由调用方 fail-closed）。"""
    import polars as pl

    path = _local_parquet()
    if not path.exists():
        return []
    try:
        df = pl.read_parquet(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("本地 user_trades parquet 读取失败: %s", e)
        return []
    if df.is_empty():
        return []
    out = df.to_dicts()
    for r in out:
        for k in ("date", "trade_date"):
            v = r.get(k)
            if hasattr(v, "isoformat"):
                r[k] = v.isoformat()
    out.sort(key=lambda r: (str(r.get("date")), str(r.get("seq"))))
    return out


@router.get("/health")
def trades_health() -> dict:
    """本地 parquet 规模 + 数据来源。"""
    recs = _load_local()
    if not recs:
        return {"ok": False, "rows": 0, "days": 0, "first": None, "last": None,
                "source": "none",
                "error": f"本地 {_local_parquet()} 不存在或为空，请先跑 import_trades.py"}
    days = sorted({str(r.get("date")) for r in recs if r.get("date")})
    return {
        "ok": True,
        "rows": len(recs),
        "days": len(days),
        "first": days[0] if days else None,
        "last": days[-1] if days else None,
        "source": "local_parquet",
    }


@router.get("")
def list_trades(
    start: str | None = Query(None, description="起始日期 YYYY-MM-DD"),
    end: str | None = Query(None, description="结束日期 YYYY-MM-DD"),
    code: str | None = Query(None, description="证券代码 (精确)"),
    action: str | None = Query(None, description="操作类型 (精确, 如 证券买入)"),
    include_cash: bool = Query(True, description="是否包含资金类流水 (code=CASH)"),
    limit: int = Query(500, ge=1, le=5000),
) -> dict:
    """交易流水列表（按日期倒序，最新在前）。"""
    recs = _load_local()
    if not recs:
        return {"items": [], "total": 0, "error": "本地交易流水表为空或不可用"}

    if start:
        recs = [r for r in recs if str(r.get("date")) >= start]
    if end:
        recs = [r for r in recs if str(r.get("date")) <= end]
    if code:
        recs = [r for r in recs if str(r.get("code")) == code]
    if action:
        recs = [r for r in recs if str(r.get("action")) == action]
    if not include_cash:
        recs = [r for r in recs if str(r.get("code")) != CASH_CODE]

    total = len(recs)
    recs.sort(key=lambda r: (str(r.get("date")), str(r.get("seq"))), reverse=True)
    return {"items": recs[:limit], "total": total}


@router.get("/summary")
def trades_summary(
    start: str | None = Query(None, description="起始日期 YYYY-MM-DD"),
    end: str | None = Query(None, description="结束日期 YYYY-MM-DD"),
) -> dict:
    """按标的汇总：买卖次数/数量/金额/费用，用于看「在这只上买卖了多少」。"""
    recs = _load_local()
    if start:
        recs = [r for r in recs if str(r.get("date")) >= start]
    if end:
        recs = [r for r in recs if str(r.get("date")) <= end]

    agg: dict[str, dict[str, Any]] = {}
    for r in recs:
        c = str(r.get("code") or "")
        if c == CASH_CODE or not c:
            continue
        a = str(r.get("action") or "")
        if a not in TRADE_ACTIONS:
            continue
        item = agg.setdefault(c, {
            "code": c, "name": r.get("name"),
            "buy_count": 0, "sell_count": 0,
            "buy_qty": 0.0, "sell_qty": 0.0,
            "buy_amount": 0.0, "sell_amount": 0.0,
            "fee": 0.0, "first_date": None, "last_date": None,
        })
        qty = float(r.get("qty") or 0)
        amt = float(r.get("amount") or 0)
        item["fee"] += float(r.get("fee") or 0)
        d = str(r.get("date"))
        if a in BUY_ACTIONS:
            item["buy_count"] += 1
            item["buy_qty"] += qty
            item["buy_amount"] += amt
        elif a in SELL_ACTIONS:
            item["sell_count"] += 1
            item["sell_qty"] += qty
            item["sell_amount"] += amt
        item["first_date"] = d if not item["first_date"] or d < item["first_date"] else item["first_date"]
        item["last_date"] = d if not item["last_date"] or d > item["last_date"] else item["last_date"]

    items = sorted(agg.values(), key=lambda x: x["last_date"] or "", reverse=True)
    for it in items:
        it["net_qty"] = round(it["buy_qty"] - it["sell_qty"], 2)
        it["fee"] = round(it["fee"], 2)
    return {"items": items, "count": len(items)}


@router.get("/positions")
def current_positions(as_of: str | None = Query(None, description="截止日期 YYYY-MM-DD")) -> dict:
    """按流水推算当前持仓（买卖净额 > 0 的标的）。

    口径：买入 qty - 卖出 qty = 持仓股数；成本用加权平均买入价估算
    （不含费用，仅作参考，非会计口径）。空头/已清仓的标的不返回。
    """
    recs = _load_local()
    if as_of:
        recs = [r for r in recs if str(r.get("date")) <= as_of]

    agg: dict[str, dict[str, Any]] = {}
    for r in recs:
        c = str(r.get("code") or "")
        if c == CASH_CODE or not c:
            continue
        a = str(r.get("action") or "")
        if a not in BUY_ACTIONS + SELL_ACTIONS:
            continue
        qty = float(r.get("qty") or 0)
        amt = float(r.get("amount") or 0)
        item = agg.setdefault(c, {
            "code": c, "name": r.get("name"),
            "qty": 0.0, "cost_amount": 0.0, "buy_qty": 0.0,
            "last_date": None, "cash_balance": None,
            "position_balance": None, "pb_date": None,
        })
        if a in BUY_ACTIONS:
            item["qty"] += qty
            item["cost_amount"] += amt
            item["buy_qty"] += qty
        else:
            item["qty"] -= qty
            # 卖出按加权成本冲减，保持剩余持仓成本不失真
            if item["buy_qty"] > 0:
                unit = item["cost_amount"] / item["buy_qty"]
                item["cost_amount"] -= unit * qty
                item["buy_qty"] -= qty
        d = str(r.get("date"))
        # 交易所口径的当日收盘持仓（Excel「股票余额」列），比买卖净额推算更准：
        # 送转股/红股/配股都不体现于买卖流水，但会进入 position_balance。
        # 取「日期最大」且该日最后一条（同日内按出现顺序，Excel 是时间倒序导出，
        # 故后出现的是更早的成交 → 应取先出现的最后状态）。
        # 注: 交割单的「股票余额」列记录的是【该笔卖出之前】的持仓
        #     (同日卖出会拆成多条, 每条都是卖出前余额), 不能当持仓用。
        #     当前持仓一律用买卖净额推算 —— 没卖完的就是还持有。
        if not item["last_date"] or d > item["last_date"]:
            item["last_date"] = d
            item["cash_balance"] = r.get("cash_balance")

    out = []
    for it in agg.values():
        qty = it["qty"]
        if abs(qty) < 1e-6:
            continue
        cost = (it["cost_amount"] / it["qty"]) if it["qty"] else 0
        out.append({
            "code": it["code"], "name": it["name"],
            "qty": round(float(qty), 2),
            "cost_price": round(cost, 4),
            "cost_amount": round(it["cost_amount"], 2),
            "last_date": it["last_date"],
            "cash_balance": it["cash_balance"],
        })
    out.sort(key=lambda x: x["cost_amount"], reverse=True)
    total_cost = round(sum(x["cost_amount"] for x in out), 2)
    cash = next((x["cash_balance"] for x in out if x["cash_balance"] is not None), None)
    return {
        "as_of": as_of or date.today().isoformat(),
        "items": out,
        "count": len(out),
        "total_cost": total_cost,
        "cash_balance": cash,
        "note": "成本为加权买入均价推算，不含手续费，仅供参考",
    }
