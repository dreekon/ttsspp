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
    /price-limits?date=YYYYMMDD&codes=sh600519,sz000001
                                   单日权威涨跌停价（codes 必填，单次 ≤200 只；
                                   全市场必须分批 —— 省略会把共享锁占住数分钟）

单日必需的理由：TSP 的 `ext_pull._assert_rows_date_if_dated()` 只在
`pull.date_param` 已配置时才校验「返回行的日期 == 目标分区日期」。若这里做成
「区间端点」，历史回补时当天数据会写进历史分区且**没有任何报错**。

## 实测事实（2026-11-02）

- `f10.limit_up_down_list()` 一次区间调用很快（1742 行 / 0.52s），但按日调用更安全。
- `limit_type` 实测三值：**0=跌停 / 1=涨停 / 3=炸板**（与明细逐行核对）。
- 同一标的同一天**不会**出现两行（161 行 / 161 个不同 full_code）。
- `summary` 是单元素 tuple，键 N002 涨 / N003 跌 / **N005 收盘涨停 / N006 收盘跌停**；
  N004 语义未证实，不落库。N007,N008 是成交额 / N009+N010 最热概念及家数 /
  N011+N012 次热 / N013+N014 第三热。
- 回补最早可到 2016-06-01。

## 用法

    # 前台跑（调试）
    scripts/trading/.venv/bin/python scripts/ops/eltdx_gateway.py --port 8775

    # 常驻（launchd com.tickflow.tsp.eltdx）
    scripts/ops/eltdx_gateway.sh
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("eltdx_gateway")

# limit_type 实测映射；未知值原样透传成 "unknown_<n>"，不静默丢行
LIMIT_TYPE_LABELS = {0: "limit_down", 1: "limit_up", 3: "broken"}

# `/price-limits` 单次请求的代码上限：网关用全局锁串行化 eltdx 调用，
# 单次全市场会把锁占住数分钟（实测），必须由调用方分批。
MAX_CODES = 200

# 通达信 market 前缀 → TSP 交易所后缀
_MARKET_SUFFIX = {"sh": "SH", "sz": "SZ", "bj": "BJ"}

# 市场情绪汇总（summary 的 N002~N014）实测自 2019-10-28 才有；再早返回空 summary。
# 明细行（limit-board 的 rows）可回溯到 2015 年，两者边界不同 —— 回补时别把
# market_mood 往 2019-10-28 之前拉，否则每天一个 502。实测依据：逐日扫
# 2019-10-08..11-08，10-25 及之前 summary 全空，10-28 起有值。
MOOD_EARLIEST = date(2019, 10, 28)

# 上游 summary 快照目录（M11）。可用 TSP_ELTDX_RAW_DIR 覆盖（测试/排障用）。
RAW_SNAPSHOT_ENV = "TSP_ELTDX_RAW_DIR"
_DEFAULT_RAW_DIR = Path(__file__).resolve().parents[2] / "data" / "eltdx_raw"
_CN_TZ = timezone(timedelta(hours=8))


def raw_snapshot_dir() -> Path:
    return Path(os.environ.get(RAW_SNAPSHOT_ENV) or _DEFAULT_RAW_DIR)


def _json_safe(value: Any) -> Any:
    """summary 里的值要能进 JSON —— 未知类型降级成字符串而不是整个快照写失败。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def snapshot_raw(
    kind: str,
    day: date,
    *,
    summary: dict | None,
    rows_count: int | None = None,
    derived: dict | None = None,
) -> Path | None:
    """把上游原始 summary 原样追加到 `data/eltdx_raw/<kind>/<date>.jsonl`。

    为什么要留原始值：同一日期同一参数两次调用，`N010/N012/N014` 实测先返回
    34/16/34、后返回 17/8/17（2026-11-05，见 todo M11）。只落派生列就永远
    无法判断"哪次是对的"，所以同一天多次调用**追加多行**，不去重、不覆盖。
    快照失败只告警，绝不影响取数（网关拿不到数据比少一份快照严重得多）。
    """
    if not summary and derived is None:
        return None
    path = raw_snapshot_dir() / kind / f"{day.isoformat()}.jsonl"
    record = {
        "kind": kind,
        "date": day.isoformat(),
        "fetched_at": datetime.now(_CN_TZ).isoformat(timespec="seconds"),
        "raw_summary": {str(k): _json_safe(v) for k, v in (summary or {}).items()},
        "rows": rows_count,
        "derived": derived,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:  # noqa: BLE001 - 磁盘满/只读都不该拖垮取数
        logger.warning("raw summary 快照写入失败 %s: %s", path, exc)
        return None
    return path


def to_tspsymbol(market: str | None, code: str | None) -> str | None:
    """`sh` + `600519` → `600519.SH`。识别不了返回 None（由调用方决定丢不丢）。"""
    if not code:
        return None
    suffix = _MARKET_SUFFIX.get((market or "").lower())
    if not suffix:
        # 兜底：6/9 开头沪市，4/8 开头北交所，其余深市
        suffix = "SH" if code[0] in "69" else ("BJ" if code[0] in "48" else "SZ")
    return f"{code}.{suffix}"


def full_code_to_tspsymbol(full_code: str | None) -> str | None:
    """eltdx 的 ``sh600519`` → TSP 的 ``600519.SH``。"""
    text = str(full_code or "").strip().lower()
    if len(text) == 8 and text[:2] in _MARKET_SUFFIX and text[2:].isdigit():
        return to_tspsymbol(text[:2], text[2:])
    head, _, suffix = text.partition(".")
    if len(head) == 6 and head.isdigit() and suffix in {"sh", "sz", "bj"}:
        return f"{head}.{suffix.upper()}"
    return to_tspsymbol(None, text)


def parse_requested_codes(raw: str | None, *, max_codes: int = MAX_CODES) -> list[str]:
    """解析 `codes=` 参数，并按批次上限 fail-fast。

    eltdx 的 `daily_price_limits` 是**一次一个请求**，网关又用全局锁串行化
    （TdxClient 是单 socket）。省略 codes 会退化成「全 A 股约 5700 只一次拉」，
    实测能把共享锁占住数分钟，期间 `/limit-board`、`/market-mood` 全部排队。
    所以这里强制分批：调用方按 ≤`max_codes` 只请求。
    """
    codes = [item.strip() for item in (raw or "").split(",") if item.strip()]
    if not codes:
        raise ValueError(
            f"codes 必填（逗号分隔，单次最多 {max_codes} 只），全市场请分批请求"
        )
    if len(codes) > max_codes:
        raise ValueError(f"codes 过多（{len(codes)} > {max_codes}），请分批请求")
    return codes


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
        # summary 原样留档：/limit-board 只返回明细行，不落这份快照的话
        # 上游汇总值的抖动事后无法复盘（M11）。
        snapshot_raw("limit_board", day, summary=summary, rows_count=len(rows))
        return rows, summary

    def price_limits(
        self, day: date, codes: list[str] | None = None
    ) -> list[dict]:
        """单日权威涨跌停价。codes 省略时覆盖全 A 股（调用方应分批）。"""
        with self._lock:
            client = self._ensure()
            table = client.helpers.daily_price_limits(codes or None, trade_date=day)
        rows = [self._price_limit_row(r, day) for r in (table.rows or [])]
        return [row for row in rows if row.get("symbol")]

    @staticmethod
    def _price_limit_row(r: Any, day: date) -> dict:
        return {
            "symbol": full_code_to_tspsymbol(getattr(r, "full_code", None)),
            "date": day.isoformat(),
            "name": _str(getattr(r, "name", None)),
            "pre_close": _num(getattr(r, "pre_close", None)),
            "limit_up": _num(getattr(r, "limit_up_price", None)),
            "limit_down": _num(getattr(r, "limit_down_price", None)),
            "limit_ratio_pct": _num(getattr(r, "limit_ratio_pct", None)),
            "limit_rule": _str(getattr(r, "limit_rule", None)),
            "limit_status": _str(getattr(r, "limit_status", None)),
            "pre_close_source": _str(getattr(r, "pre_close_source", None)),
        }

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
        rows, summary = self.limit_board(day)
        if not summary:
            raise RuntimeError(f"{day} 无市场汇总数据（summary 为空）")
        # 口径实测（54 个交易日 × 本地全量日K+理论涨跌停价，见
        # docs/archive/data-remediation-plan-2026-11-05.md §8.1）：
        #   N005 = 收盘涨停家数（MAE 0.69）、N006 = 收盘跌停家数（MAE 1.07）
        #   N004 语义未证实（对「盘中触板」MAE 48.94），**不落库**
        # summary 里没有「炸板」字段，只能由明细行派生（对「触板−收盘涨停」MAE 1.13）。
        # 2026-11-05 修前落盘 77/86/0、修后应为 86/0/49。
        broken = sum(1 for r in rows if r.get("limit_type") == "broken")
        mood_row = {
            "date": day.isoformat(),
            "up": _num(summary.get("N002")),
            "down": _num(summary.get("N003")),
            "limit_up": _num(summary.get("N005")),
            "limit_down": _num(summary.get("N006")),
            "broken": broken,
            "amount": _num(summary.get("N007")),
            "amount_alt": _num(summary.get("N008")),
            "hot1": _str(summary.get("N009")),
            "hot1_count": _num(summary.get("N010")),
            "hot2": _str(summary.get("N011")),
            "hot2_count": _num(summary.get("N012")),
            "hot3": _str(summary.get("N013")),
            "hot3_count": _num(summary.get("N014")),
        }
        # 派生行 + 它来自哪次 summary 一起留档：回补/重跑时能对上号。
        snapshot_raw(
            "market_mood",
            day,
            summary=summary,
            rows_count=len(rows),
            derived=mood_row,
        )
        return mood_row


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

    @app.get("/price-limits")
    def price_limits(
        date_q: str | None = Query(None, alias="date"),
        codes: str | None = Query(None, description="逗号分隔，支持 sh600519 / 600519.SH"),
    ) -> Any:
        try:
            day = parse_day(date_q, required=True)
            wanted = parse_requested_codes(codes)
            rows = src.price_limits(day, wanted)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        except Exception as e:
            logger.exception("price_limits 失败")
            raise HTTPException(status_code=502, detail=f"eltdx 拉取失败: {e}") from e
        return JSONResponse(rows)

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="eltdx 本地 HTTP 网关")
    ap.add_argument("--host", default="127.0.0.1", help="监听地址（默认只本机）")
    # 8775 才是本网关的端口；8765 已被 Hermes sidecar 占用（它也会回 /health）。
    ap.add_argument("--port", type=int, default=8775)
    args = ap.parse_args()

    import uvicorn

    app = create_app()
    logger.info("eltdx gateway 监听 http://%s:%d", args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
