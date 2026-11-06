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

- `core_ready`: enriched 分区行数达到全市场 90%。
  未就绪 → 触发重试; 次日 08:00 仍未就绪 → 报失败。
  **不看 `quote_ts`** —— 它只反映写入路径, 不反映数据是否收盘定版(见
  `compute_readiness` 里的说明)。
- `ext_ready`: 增强数据(估值 ext / 分钟K)。未就绪只报「缺失清单」,
  **不判失败** —— 沿用 2026-10-23 的既定口径 (扩展字段是锦上添花, 缺了
  页面/实时行情/主策略照常工作, 计入失败会让人误以为「数据没同步成」)。
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, timezone
from pathlib import Path
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

STATE_DIR = "pipeline_state"

# enriched 分区行数达到全市场标的的多少比例才算「这份分区是完整的」。
# 2026-11-02 的残片只有 3 只 (全市场 5890 只), 覆盖率 0.05%, 远低于此阈值;
# 正常交易日覆盖率都在 94% 以上 (5568/5890), 阈值留足扰动空间。
ENRICHED_COVERAGE_MIN = 0.90

# 诊断用: enriched 分区里 quote_ts 落在 15:00 之后的行占比。
# **不参与 core_ready 判定** —— quote_ts 只反映「哪条代码路径写的」:
# quote_service 与 sync_daily_by_quotes 会填, sync_and_persist_daily_batch
# (fuyao 历史接口) 不填。2026-11-03 的分区 quote_ts 全空但收盘价与 fuyao
# 逐只一致, 拿它当判据会误判为「数据没到」。
CLOSE_BASIS_MIN = 0.80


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


# 收盘定版的最早时刻: 15:00 之后生成的快照才算「收盘价」。
# 盘中快照的 quote_ts 落在此刻之前, 用它算出的涨跌停家数会把「此刻正封板/
# 正炸板」误当成「收盘封板/收盘炸板」—— 2026-11-02 regime 涨停写成 51 (真值 126)
# 就是这个原因。
CLOSE_TS_FLOOR = (15, 0)


def _close_floor_ms(day: date) -> int:
    """当日 15:00 (Asia/Shanghai) 的 epoch 毫秒。

    中国无夏令时, 固定 +08:00 换算, 不依赖 tzdata。
    """
    from datetime import datetime as _dt

    # 用 UTC 时间戳直接构造: 上海 15:00 == UTC 07:00
    ts = _dt(day.year, day.month, day.day, CLOSE_TS_FLOOR[0] - 8, CLOSE_TS_FLOOR[1],
             tzinfo=timezone.utc)
    return int(ts.timestamp() * 1000)


def close_basis_ratio(data_dir: Path, day: date) -> float | None:
    """某日 enriched 分区里, quote_ts 落在收盘后的行数占比。

    这是「这份分区是不是收盘定版」的唯一可靠判据 ——
    `kline_daily` 的 quote_ts 几乎全为空 (只有 quote_service 实时写的少数行有值),
    所以只能看 enriched。

    - 返回 None: 分区不存在或读不动
    - 返回 0.0:  分区存在但没有一条收盘后快照 (盘中数据或历史回补写的, 不带 quote_ts)

    实测参照: 2026-10-30 = 1.0 (5570 行全 15:00:07), 2026-11-02 = 1.0 (全 15:00:58),
    2026-11-03 盘中 = 0.0 (5569 行 quote_ts 全空)。
    """
    path = Path(data_dir) / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
    if not path.exists():
        return None
    try:
        df = pl.scan_parquet(path).select(
            pl.len().alias("total"),
            pl.col("quote_ts").drop_nulls().alias("ts"),
        ).collect()
        total = int(df["total"][0]) if df.height else 0
        if total <= 0:
            return 0.0
        ts = df["ts"].to_list()
        if not ts:
            return 0.0
        floor_ms = _close_floor_ms(day)
        after = sum(1 for v in ts if v is not None and v >= floor_ms)
        return round(after / total, 4)
    except Exception as e:  # noqa: BLE001
        logger.warning("读 enriched quote_ts 失败 %s: %s", path, e)
        return None


def compute_readiness(result: dict[str, Any], data_dir: Path, day: date) -> dict[str, Any]:
    """从 run_now 的返回值 + 分区实际行数推导就绪状态。

    返回 {"core_ready", "ext_ready", "missing", "coverage"}。
    """
    universe = int(result.get("universe_size") or 0)
    rows = enriched_rows_for(data_dir, day)
    coverage = round(rows / universe, 4) if universe > 0 else 0.0
    basis = close_basis_ratio(data_dir, day)

    # 不能用 run_now 的 `daily_days` 判断「今天的数据到没到」——
    # 它算的是 `(today - start_date).days`, 而管道更新今日数据时
    # start_date 就是 today, 于是它**恒为 0**(见 daily_pipeline 的
    # `sync_daily: [今天 ~ 今天] done, 0 days`), 拿它当判据永远判未就绪。
    #
    # 判据只有一条: **行数覆盖够**。
    #
    # 曾经试过用 `close_basis`(quote_ts 落在 15:00 之后的比例)判断「这份分区
    # 是不是收盘定版」, 那是错的: `quote_ts` 只反映「哪条代码路径写的」, 不反映
    # 「数据是不是收盘价」。实测 2026-11-03 的 kline_daily 分区 5569 行
    # quote_ts 全空, 但与 fuyao 权威值逐只比对(000001.SZ 11.77/11.56、
    # 300750.SZ 249.32/240.95、600519.SH 1480.0/1450.0)完全一致 —— 数据是对的,
    # 只是走 `sync_and_persist_daily_batch`(fuyao 历史接口)不填 quote_ts。
    #
    # 「是不是收盘数据」改由**时间窗口**保证: 重试 job 从 20:00 起跑,
    # 那时 fuyao 的当日收盘数据必然已出。`close_basis` 保留为诊断字段。
    rows_ok = universe > 0 and coverage >= ENRICHED_COVERAGE_MIN
    core_ready = bool(rows_ok)

    missing: list[str] = []
    if coverage < ENRICHED_COVERAGE_MIN:
        missing.append(
            f"日K (enriched 分区仅 {rows}/{universe} 行, 覆盖率 {coverage:.1%})"
            if universe > 0 else "日K (标的总数为 0, 无法判断)"
        )

    # 增强层: 只在核心已就绪时才报 —— 核心都没到时罗列增强层缺失会淹没真正的原因。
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
        "close_basis": basis,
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
            "close_basis": ready["close_basis"],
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
                "enriched_rows": ready["enriched_rows"],
                "close_basis": ready["close_basis"],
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


def etf_coverage(data_dir: Path, day: date) -> dict[str, Any]:
    """当日 ETF 日K分区的品种覆盖情况。

    **为什么不并入 core_ready**: 2026-11-05 之前的凌晨重试判据只有股票 enriched
    行数, ETF 分区从 2176 只掉到 2109 只(丢 87 只 REIT/LOF)照样被判「就绪」。
    但也不能直接把它并进 core_ready —— 那样重试会整夜重跑整条管道。正确做法是
    **单独报**, 由 08:00 的数据就绪告警把它说出来 (见 `missing_summary`)。

    返回 {"available", "rows", "prev_rows", "lost", "ratio", "ok"}:
    - `available` False 表示当日分区不存在 (ETF 该日完全没写)
    - `lost` 是相对**前一交易日分区**丢掉的品种数
    - `ok` = 分区存在且丢失数在容差内
    """
    from app.services.daily_partition_audit import (
        diff_day,
        list_partition_days,
        symbol_loss_tolerance,
    )

    days = [d for d in list_partition_days(data_dir, "kline_etf_daily") if d < day.isoformat()]
    path = Path(data_dir) / "kline_etf_daily" / f"date={day.isoformat()}" / "part.parquet"
    if not path.exists():
        return {"available": False, "rows": 0, "prev_rows": 0,
                "lost": 0, "ratio": 0.0, "ok": False}
    d = diff_day(data_dir, "kline_etf_daily", day.isoformat(), days[-1] if days else None)
    return {
        "available": True,
        "rows": d.rows,
        "prev_rows": d.prev_rows,
        "lost": len(d.lost),
        "ratio": round(d.lost_ratio, 4),
        "ok": len(d.lost) <= symbol_loss_tolerance(d.prev_rows),
    }


def missing_summary(data_dir: Path, day: date) -> list[str]:
    """今日仍未就绪的数据项, 供 08:00 报警使用。空列表 = 全部就绪。

    除了管道自己记的 `missing`, 这里**再加一条 ETF 品种覆盖检查** ——
    管道的 core_ready 只看股票 enriched 行数, ETF 分区丢品种它发现不了
    (2026-11-04 丢了 87 只 REIT/LOF 却一直显示就绪)。
    """
    out: list[str] = []
    state = load_state(data_dir, day)
    if state is None:
        out.append(f"{day.isoformat()} 管道完全没有运行记录")
    else:
        out.extend(state.get("missing") or [])

    try:
        cov = etf_coverage(data_dir, day)
    except Exception as e:  # noqa: BLE001 — 检查本身不能拖垮报警
        logger.warning("ETF 覆盖检查失败 %s: %s", day, e)
        return out
    if not cov["available"]:
        out.append(f"ETF 日K ({day.isoformat()} 分区不存在)")
    elif not cov["ok"]:
        out.append(
            f"ETF 日K (较前一交易日少 {cov['lost']} 只, {cov['prev_rows']} → {cov['rows']} 行)"
        )
    return out
