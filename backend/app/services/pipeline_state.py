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
from datetime import date, datetime, timedelta, timezone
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
    """读某日 enriched 分区的行数, 分区不存在返回 0。

    读**整个分区目录**, 不拼死 `part.parquet`。2026-11-10 那一夜就是被这个字面量
    坑的: 数据 23:23 已经落盘, 但落在 `part-stream-0.parquet` 上, 这里读到 0 行 →
    `core_ready=False` → 凌晨 8 轮重试全部判「未就绪」并真跑了一遍完整管道。
    就绪判定读的是「盘上有没有数据」, 不是「有没有按我预期的名字命名」。
    """
    day_dir = Path(data_dir) / "kline_daily_enriched" / f"date={day.isoformat()}"
    if not day_dir.is_dir():
        return 0
    files = sorted(p for p in day_dir.glob("part*.parquet") if p.is_file())
    if not files:
        return 0
    try:
        return int(pl.scan_parquet(files).select(pl.len()).collect().item())
    except Exception as e:  # noqa: BLE001 — 读不动就当没有, 交由重试补
        logger.warning("读 enriched 分区失败 %s: %s", day_dir, e)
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
    day_dir = Path(data_dir) / "kline_daily_enriched" / f"date={day.isoformat()}"
    files = sorted(p for p in day_dir.glob("part*.parquet") if p.is_file()) if day_dir.is_dir() else []
    if not files:
        return None
    try:
        df = pl.scan_parquet(files).select(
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
        logger.warning("读 enriched quote_ts 失败 %s: %s", day_dir, e)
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


# 同一交易日连续多少轮未就绪就停止自动重试。
# 2026-11-10 那一夜撞了 10 轮(20:00~07:00 每小时一次), 每轮都真跑完整条管道
# (单轮 75 分钟), 日志里每轮一行 `ERROR scheduled daily_pipeline failed`,
# 但**没有任何机制在看这个信号** —— 它一直撞到窗口结束。3 轮足够区分
# 「源端数据晚了」和「管道坏了」: 前者通常在 1~2 轮内自愈。
RETRY_MAX_CONSECUTIVE_FAILURES = 3

# 熔断后仍允许「探测性补跑」的最小间隔(小时)。
# 熔断的动机是「别每小时白烧一整夜的算力」, 但上游晚到(2026-11-24 的形态)时,
# 完全停手会让数据到达后仍要等人工触发。折中: 同一 target 两次探测至少隔
# 这个冷却窗口 —— 夜间窗口(20:00~07:00)最多约 3 次, 远低于熔断前的每小时一次,
# 上游当晚到达仍能自动恢复。调大更省算力但拉长恢复延迟。
RETRY_PROBE_COOLDOWN_HOURS = 4


def consecutive_failures(data_dir: Path, day: date) -> int:
    """某交易日尾部连续「未就绪」的轮次数。

    只看 attempts 的**尾部连续段**: 中间成功过一次就清零。这样「晚上 19:00 没就绪
    → 20:00 补跑成功」不会被算成 2 次失败, 而 11-10 那种「每轮都跑完但每轮都
    未就绪」会稳定累加。

    注意判据是 `core_ready` 而不是「有没有抛异常」: 11-10 的 10 轮里有几轮是
    抛了 PipelineStageError 的, 但更多轮是**跑完、没抛、只是数据不全**。
    两种都该计入, 因为对下游来说结果一样 —— 拿不到当天的收盘数据。
    """
    state = load_state(data_dir, day)
    if not state:
        return 0
    streak = 0
    for attempt in reversed(list(state.get("attempts") or [])):
        if attempt.get("core_ready"):
            break
        streak += 1
    return streak


def claim_escalation(data_dir: Path, day: date) -> bool:
    """认领「这一天的熔断告警」; 返回 True 表示本次由调用方发出。

    重试 job 每小时跑一次, 同一个故障不该推 10 条告警。标记写进状态文件而不是
    放进程内变量: 服务重启后仍记得今天已经报过, 否则重启一次就重推一轮。
    只写这一个键, 不动 attempts —— 熔断后不再产生新的运行记录。
    """
    path = _state_path(data_dir, day)
    state: dict[str, Any] = {}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            logger.warning("pipeline_state 读取失败(升级告警标记): %s", e)
            state = {}
    if state.get("retry_escalated_at"):
        return False
    state["retry_escalated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    state.setdefault("date", day.isoformat())
    _atomic_write_json(path, state)
    return True


def mark_recovery_probe(data_dir: Path, day: date, now: datetime) -> bool:
    """熔断后「探测性补跑」的门票: 冷却期外返回 True 并登记探测时刻。

    - `recovery_probe_at` 可解析且距 `now` 不足 `RETRY_PROBE_COOLDOWN_HOURS`,
      返回 False(本轮不补跑);
    - 否则写入/覆盖 `recovery_probe_at` 并返回 True。

    只写这一个键: attempts / core_ready / retry_escalated_at 都不动 ——
    保持「告警只发一次」的 claim_escalation 语义, 探测补跑不产生新的熔断告警。

    **未来时间戳视为「冷却已过」。** 若 `recovery_probe_at` 晚于 `now`(时钟回拨 /
    NTP 校正 / 手工改过状态文件), 朴素的 `now - last < cooldown` 差值恒为负 →
    永远判冷却中 → 探测被永久跳过, 熔断恢复静默失效(正是本次要消灭的那类问题)。
    未来时间戳不可能来自本函数的正常写入, 故按「记录无效、允许探测」处理,
    并由本次写入覆盖成正确值。
    """
    path = _state_path(data_dir, day)
    state: dict[str, Any] = {}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 — 状态文件损坏按「未探测过」处理
            logger.warning("pipeline_state 读取失败(恢复探测标记): %s", e)
            state = {}
    now_naive = now.replace(tzinfo=None) if now.tzinfo is not None else now
    last_raw = state.get("recovery_probe_at")
    if last_raw:
        try:
            last = datetime.strptime(str(last_raw), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            last = None
        if (
            last is not None
            and last <= now_naive
            and now_naive - last < timedelta(hours=RETRY_PROBE_COOLDOWN_HOURS)
        ):
            return False
    state["recovery_probe_at"] = now_naive.strftime("%Y-%m-%d %H:%M:%S")
    state.setdefault("date", day.isoformat())
    _atomic_write_json(path, state)
    return True


def last_unready_trading_day(
    data_dir: Path, today: date, *, lookback: int = 10,
) -> date | None:
    """从 `today` 的**上一交易日**往回找, 最近一个「未就绪」的交易日; 全就绪返回 None。

    **08:00 的告警必须报这个, 不能报「今天」。** 2026-11-11 08:00 的真实情况是
    11-10 的数据没到, 而 11-11 根本还没收盘 —— 旧文案报的是「2026-11-11 管道完全
    没有运行记录; ETF 日K (2026-11-11 分区不存在)」, 看告警的人会去查一个当天还
    没发生的事情, 根因(11-10)反而没被提到。同理凌晨重试补的也是上一交易日。

    因此 `today` 本身**不参与判定**: 它的管道要到当天盘后才会跑, 早上没有状态
    是正常形态, 不是「未就绪」。要判断今天, 用 `core_ready` 而不是这个函数。

    只看最近 `lookback` 个交易日: 更早的日子即使缺数也已经过了处置窗口,
    每天重复报旧账会让告警失去信噪比。
    """
    from app.services.trading_calendar import previous_trading_day

    day = previous_trading_day(today, data_dir)
    for _ in range(max(1, lookback)):
        if day is None:
            return None
        if not core_ready(data_dir, day):
            return day
        day = previous_trading_day(day, data_dir)
    return None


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
    day_dir = Path(data_dir) / "kline_etf_daily" / f"date={day.isoformat()}"
    # 同样不拼死 `part.parquet`: 首写分区会落在 `part-stream-{i}.parquet` 上。
    if not (day_dir.is_dir() and any(day_dir.glob("part*.parquet"))):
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
