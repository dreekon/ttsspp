#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""eltdx 本地 HTTP 网关 —— TSP 唯一会 import eltdx 的常驻进程。

## 为什么单独一个进程

eltdx 是 **Non-Commercial Research** 许可的第三方库，带 Mach-O x86_64 原生库，
import 时还会连通达信 7709 主站。这三条都不该进 backend 运行时，所以：

    本进程（scripts/trading/.venv 的 python，含 eltdx + fastapi）
        │  只在本机 127.0.0.1 监听
        ▼
    TSP 的 PullScheduler / GenericHTTPProvider 走 HTTP 取数
        │
        ▼
    data/ext_data/<id>/timeseries/date=*/part.parquet  ← backend 只读 Parquet

backend **永不** import eltdx。与交易日历采集（`collect_trading_calendar.py`）同一套理由。

## 端点约定

全部 GET，返回 **扁平行数组**，代码统一 `600519.SH` 格式（TSP 契约）：

    /health                        服务与通达信连接状态
    /limit-board?date=YYYYMMDD     涨停/跌停/炸板明细（单日必需，保分区不污染）
    /market-mood?date=YYYYMMDD     市场涨跌家数 + 最热概念 Top3（单行）

单日必需的理由：TSP 的 `ext_pull._assert_rows_date_if_dated()` 只在
`pull.date_param` 已配置时才校验「返回行的日期 == 目标分区日期」。若这里做成
「区间端点」，历史回补时当天数据会写进历史分区且**没有任何报错**。

## 实测事实（2026-11-02）

- `f10.limit_up_down_list()` 一次区间调用很快（1742 行 / 0.52s），但按日调用更安全。
- `limit_type` 实测三值：**0=跌停 / 1=涨停 / 3=炸板**（经 summary 的涨停数 76 核对）。
- 同一标的同一天**不会**出现两行（161 行 / 161 个不同 full_code）。
- `summary` 是单元素 tuple，键 N002 涨 / N003 跌 / N004 涨停 / N005 跌停 / N006 炸板 /
  N007,N008 成交额 / N009+N010 最热概念及家数 / N011+N012 次热 / N013+N014 第三热。
- 回补最早可到 2016-06-01。

## 用法

    # 前台跑（调试）
    scripts/trading/.venv/bin/python scripts/ops/eltdx_gateway.py --port 8765

    # 常驻（launchd com.tickflow.tsp.eltdx）
    scripts/ops/eltdx_gateway.sh
"""

from __future__ import annotations

import argparse
import logging
import threading
from datetime import date, datetime
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("eltdx_gateway")

# limit_type 实测映射；未知值原样透传成 "unknown_<n>"，不静默丢行
LIMIT_TYPE_LABELS = {0: "limit_down", 1: "limit_up", 3: "broken"}

# 通达信 market 前缀 → TSP 交易所后缀
_MARKET_SUFFIX = {"sh": "SH", "sz": "SZ", "bj": "BJ"}

# 市场情绪汇总（summary 的 N002~N014）实测自 2019-10-28 才有；再早返回空 summary。
# 明细行（limit-board 的 rows）可回溯到 2015 年，两者边界不同 —— 回补时别把
# market_mood 往 2019-10-28 之前拉，否则每天一个 502。实测依据：逐日扫
# 2019-10-08..11-08，10-25 及之前 summary 全空，10-28 起有值。
MOOD_EARLIEST = date(2019, 10, 28)


def to_tspsymbol(market: str | None, code: str | None) -> str | None:
    """`sh` + `600519` → `600519.SH`。识别不了返回 None（由调用方决定丢不丢）。"""
    if not code:
        return None
    suffix = _MARKET_SUFFIX.get((market or "").lower())
    if not suffix:
        # 兜底：6/9 开头沪市，4/8 开头北交所，其余深市
        suffix = "SH" if code[0] in "69" else ("BJ" if code[0] in "48" else "SZ")
    return f"{code}.{suffix}"


def _num(v: Any) -> float | None:
    """eltdx 的数值字段可能是 int/float/None；NaN 一律转 None。"""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # NaN


def _str(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


class OutOfRangeError(ValueError):
    """请求日期超出该端点数据覆盖范围（不是服务故障，回补时应跳过而非重试）。"""


class EltdxSource:
    """eltdx 客户端的薄封装 —— 惰性连接 + 锁保护。

    eltdx 的 TdxClient 不是线程安全的（内部单 socket），而 FastAPI 默认跑在线程池里，
    所以所有调用串行化。网关 QPS 很低（一天几次），串行不是瓶颈。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: Any = None

    def _ensure(self) -> Any:
        if self._client is None:
            import eltdx  # 惰性：没装 eltdx 时 /health 仍可返回错误而不是进程起不来

            logger.info("连接通达信主站…")
            self._client = eltdx.TdxClient()
            logger.info("通达信已连接")
        return self._client

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None

    # -- 能力 ---------------------------------------------------------------

    def limit_board(self, day: date) -> tuple[list[dict], dict | None]:
        """单日涨停/跌停/炸板明细 + 市场汇总。返回 (rows, summary)。"""
        with self._lock:
            client = self._ensure()
            ladder = client.f10.limit_up_down_list(
                day.isoformat(), day.isoformat(), include_summary=True
            )
        rows = [self._row_to_dict(r, day) for r in (ladder.rows or [])]
        summary = ladder.summary[0] if getattr(ladder, "summary", None) else None
        return rows, summary

    @staticmethod
    def _row_to_dict(r: Any, day: date) -> dict:
        limit_type = getattr(r, "limit_type", None)
        label = LIMIT_TYPE_LABELS.get(limit_type, f"unknown_{limit_type}")
        return {
            "symbol": to_tspsymbol(getattr(r, "market", None), getattr(r, "code", None)),
            "date": day.isoformat(),
            "name": _str(getattr(r, "name", None)),
            "limit_type": label,
            "limit_reason": _str(getattr(r, "limit_reason", None)),
            "limit_reason_extra": _str(getattr(r, "limit_reason_extra", None)),
            "industry": _str(getattr(r, "industry", None)),
            "seal_amount": _num(getattr(r, "seal_amount", None)),
            "limit_time": _str(getattr(r, "limit_time", None)),
            "broken_count": _num(getattr(r, "broken_count", None)),
            "board_level": _num(getattr(r, "board_level", None)),
            "highest_board_level": _num(getattr(r, "highest_board_level", None)),
            "consecutive_limit_days": _num(getattr(r, "consecutive_limit_days", None)),
            "success_rate": _num(getattr(r, "success_rate", None)),
        }

    def market_mood(self, day: date) -> dict:
        """市场涨跌家数 + 最热概念 Top3。

        eltdx 只在 2019-10-28 之后提供这份汇总；更早的日期返回空 summary。
        这里显式拒绝而不是抛 502，让调用方一眼看出是「本来就没有」而非「服务坏了」。
        """
        if day < MOOD_EARLIEST:
            raise OutOfRangeError(
                f"市场情绪汇总自 {MOOD_EARLIEST} 起才有，{day} 超出范围（明细行可回溯更早，"
                "走 /limit-board 而不是 /market-mood）"
            )
        _, summary = self.limit_board(day)
        if not summary:
            raise RuntimeError(f"{day} 无市场汇总数据（summary 为空）")
        return {
            "date": day.isoformat(),
            "up": _num(summary.get("N002")),
            "down": _num(summary.get("N003")),
            "limit_up": _num(summary.get("N004")),
            "limit_down": _num(summary.get("N005")),
            "broken": _num(summary.get("N006")),
            "amount": _num(summary.get("N007")),
            "amount_alt": _num(summary.get("N008")),
            "hot1": _str(summary.get("N009")),
            "hot1_count": _num(summary.get("N010")),
            "hot2": _str(summary.get("N011")),
            "hot2_count": _num(summary.get("N012")),
            "hot3": _str(summary.get("N013")),
            "hot3_count": _num(summary.get("N014")),
        }


def parse_day(raw: str | None, *, required: bool) -> date | None:
    if not raw:
        if required:
            raise ValueError("date 必填 (YYYYMMDD 或 YYYY-MM-DD)")
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法解析日期 '{raw}'，应为 YYYYMMDD 或 YYYY-MM-DD")


def create_app(source: EltdxSource | None = None) -> Any:
    """构造 FastAPI app。source 可注入（测试用假实现，不打网络）。"""
    from fastapi import FastAPI, HTTPException, Query
    from fastapi.responses import JSONResponse

    src = source or EltdxSource()
    app = FastAPI(title="eltdx gateway", version="1.0.0", docs_url="/docs")

    @app.on_event("shutdown")
    def _shutdown() -> None:  # pragma: no cover - 进程退出
        src.close()

    @app.get("/health")
    def health() -> dict:
        ok = True
        detail = "ok"
        try:
            import eltdx  # noqa: F401
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"eltdx 不可用: {e}"
        return {"ok": ok, "service": "eltdx-gateway", "detail": detail}

    @app.get("/limit-board")
    def limit_board(date_q: str | None = Query(None, alias="date")) -> Any:
        try:
            day = parse_day(date_q, required=True)
            rows, _ = src.limit_board(day)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            logger.exception("limit_board 失败")
            raise HTTPException(status_code=502, detail=f"eltdx 拉取失败: {e}") from e
        # 丢掉无法归一成 代码.交易所 的行（TSP 侧 symbol 是硬要求）
        clean = [r for r in rows if r.get("symbol")]
        if len(clean) != len(rows):
            logger.warning("limit_board 丢弃 %d 行无 symbol", len(rows) - len(clean))
        return JSONResponse(clean)

    @app.get("/market-mood")
    def market_mood(date_q: str | None = Query(None, alias="date")) -> Any:
        try:
            day = parse_day(date_q, required=True)
            row = src.market_mood(day)
        except OutOfRangeError as e:
            # 404 而不是 502：告诉回补器「这天本来就没有」，不用重试
            raise HTTPException(status_code=404, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:  # noqa: BLE001
            logger.exception("market_mood 失败")
            raise HTTPException(status_code=502, detail=f"eltdx 拉取失败: {e}") from e
        return JSONResponse([row])

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="eltdx 本地 HTTP 网关")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认只本机）")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()

    import uvicorn

    app = create_app()
    logger.info("eltdx gateway 监听 http://%s:%d", args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
