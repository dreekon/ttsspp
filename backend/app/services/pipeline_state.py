"""盘后管道「当日数据就绪」状态记录 —— 供重试调度判断是否需要补跑。

## 为什么需要这个

2026-11-02 的真实事故: 19:00 管道跑完时 fuyao 的收盘数据还没到
(`日K批量同步: 320/5890 标的本轮入库 0 行` / `sync_daily: done, 0 days`),
LGDB 的估值索引也没有这天 (`ext 回补 2026-11-02: 索引中无该日期键`)。
但管道照常往下走, 用「盘中快照」当收盘价算出 regime, 把 11-02 的涨停数
写成 51 (真值 126)。之后数据补全了, regime 却**再也没重算** —— 因为
`compute_regime_incremental` 只看 enriched 分区存不存在, 不看上游是否收盘定版。

所以这里记录两件事:
1. **每次管道跑完的各步骤实际产出**(attempts 列表), 让「今天数据到没到」可判定;
2. **算结果时上游的快照**(upstream), 让「上游后来补全了 → 该重算」可判定。

## 判据为什么不写死「检查哪几张表」

只从 `run_now()` 的返回值推导 (`daily_days` / `enriched_days` / `universe_size` /
`ext_backfill_rows` ...)。以后新增数据源只要它往 `run_now` 的 result 里报行数,
就自动纳入判定, 不需要改这里。

## 两层门禁

- `core_ready`: 日K 已入库 **且** enriched 分区行数达到全市场 90%。
  未就绪 → 触发重试; 次日 08:00 仍未就绪 → 报失败。
- `ext_ready`: 增强数据(估值 ext / 分钟K)。未就绪只报「缺失清单」,
  **不判失败** —— 沿用 2026-10-23 的既定口径 (扩展字段是锦上添花, 缺了
  页面/实时行情/主策略照常工作, 计入失败会让人误以为「数据没同步成」)。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

STATE_DIR = "pipeline_state"

# enriched 分区行数达到全市场标的的多少比例才算「这份分区是完整的」。
# 2026-11-02 的残片只有 3 只 (全市场 5890 只), 覆盖率 0.05%, 远低于此阈值;
# 正常交易日覆盖率都在 94% 以上 (5568/5890), 阈值留足扰动空间。
ENRICHED_COVERAGE_MIN = 0.90


def _state_path(data_dir: Path, day: date) -> Path:
    return Path(data_dir) / STATE_DIR / f"{day.isoformat()}.json"


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def enriched_rows_for(data_dir: Path, day: date) -> int:
    """读某日 enriched 分区的行数, 分区不存在返回 0。"""
    path = Path(data_dir) / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
    if not path.exists():
        return 0
    try:
        return int(pl.scan_parquet(path).select(pl.len()).collect().item())
    except Exception as e:  # noqa: BLE001 — 读不动就当没有, 交由重试补
        logger.warning("读 enriched 分区失败 %s: %s", path, e)
        return 0


def compute_readiness(result: dict[str, Any], data_dir: Path, day: date) -> dict[str, Any]:
    """从 run_now 的返回值 + 分区实际行数推导就绪状态。

    返回 {"core_ready", "ext_ready", "missing", "coverage"}。
    """
    universe = int(result.get("universe_size") or 0)
    rows = enriched_rows_for(data_dir, day)
    coverage = round(rows / universe, 4) if universe > 0 else 0.0
    daily_days = int(result.get("daily_days") or 0)

    core_ready = bool(daily_days > 0 and universe > 0 and coverage >= ENRICHED_COVERAGE_MIN)

    missing: list[str] = []
    if daily_days <= 0:
        missing.append("日K (上游当日收盘数据未到)")
    elif coverage < ENRICHED_COVERAGE_MIN:
        missing.append(f"enriched 分区不完整 ({rows}/{universe} 行, 覆盖率 {coverage:.1%})")

    # 增强层: 只在「有配置/有拉取动作」时才要求 —— 0 行且无 error 说明该阶段被跳过,
    # 不算缺失; 0 行但有 error 或 daily 已就绪却取不到, 才记缺失。
    ext_rows = int(result.get("ext_backfill_rows") or 0)
    ext_err = result.get("ext_backfill_error")
    if ext_rows <= 0 and core_ready:
        missing.append(
            f"估值 ext{' (取数出错: ' + str(ext_err)[:80] + ')' if ext_err else ' (上游该日数据未入库)'}"
        )
    ext_ready = ext_rows > 0

    return {
        "core_ready": core_ready,
        "ext_ready": ext_ready,
        "missing": missing,
        "coverage": coverage,
        "enriched_rows": rows,
        "universe_size": universe,
    }


def record_attempt(
    data_dir: Path,
    day: date,
    result: dict[str, Any],
    *,
    trigger: str,
) -> dict[str, Any]:
    """追加一次管道运行记录, 返回最新的状态字典。

    `trigger` 区分入口 ("cron" / "retry" / "manual"), 用于事后判断
    「到底哪一次跑出来的数据被 downstream 用上了」。
    """
    path = _state_path(data_dir, day)
    state: dict[str, Any] = {}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 — 状态文件损坏不应阻断管道
            logger.warning("pipeline_state 读取失败, 重建: %s", e)
            state = {}

    ready = compute_readiness(result, data_dir, day)
    attempts = list(state.get("attempts") or [])
    attempts.append(
        {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "trigger": trigger,
            "daily_days": int(result.get("daily_days") or 0),
            "enriched_days": int(result.get("enriched_days") or 0),
            "enriched_rows": ready["enriched_rows"],
            "universe_size": ready["universe_size"],
            "coverage": ready["coverage"],
            "ext_backfill_rows": int(result.get("ext_backfill_rows") or 0),
            "minute_rows": int(result.get("minute_rows") or 0),
            "stage_errors": list(result.get("stage_errors") or [])[:5],
            "core_ready": ready["core_ready"],
            "ext_ready": ready["ext_ready"],
        }
    )

    state.update(
        {
            "date": day.isoformat(),
            "attempts": attempts[-20:],  # 一天最多跑几次, 留 20 条足够
            "core_ready": ready["core_ready"],
            "ext_ready": ready["ext_ready"],
            "missing": ready["missing"],
            # 上游快照: downstream(regime) 落盘时用它登记「我是基于什么算的」,
            # 之后上游补齐了就能据此判定该重算。
            "upstream": {
                "daily_days": int(result.get("daily_days") or 0),
                "enriched_rows": ready["enriched_rows"],
                "ext_rows": int(result.get("ext_backfill_rows") or 0),
            },
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    _atomic_write_json(path, state)
    return state


def load_state(data_dir: Path, day: date) -> dict[str, Any] | None:
    """读某日状态, 不存在返回 None。"""
    path = _state_path(data_dir, day)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning("pipeline_state 解析失败 %s: %s", path, e)
        return None


def core_ready(data_dir: Path, day: date) -> bool:
    """今日核心数据是否已就绪(供重试任务判断要不要再跑一遍)。

    没有状态文件时返回 False —— 19:00 那次可能根本没跑成(服务重启/崩溃),
    这种情况正需要重试兜底。
    """
    state = load_state(data_dir, day)
    if state is None:
        return False
    return bool(state.get("core_ready"))


def missing_summary(data_dir: Path, day: date) -> list[str]:
    """今日仍未就绪的数据项, 供 08:00 报警使用。空列表 = 全部就绪。"""
    state = load_state(data_dir, day)
    if state is None:
        return [f"{day.isoformat()} 管道完全没有运行记录"]
    return list(state.get("missing") or [])
