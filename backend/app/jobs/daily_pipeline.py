"""盘后管道 + 盘前维表同步。

调度:
  09:10 盘前 — 同步个股维表 instruments (全量覆盖)
  15:35 盘后 — 日K同步 + 增量除权因子 + enriched 计算 + 刷新视图
  (默认 15:35: 盘后固定价 15:30 终止 + 供应商日线定稿缓冲, 见 preferences)

盘后同步策略:
  日 K: QuoteService 交易时段已实时落盘 → 有数据时跳过 batch,首次拉 1 年区间
  除权因子: 从已有数据最新日期的下一天开始增量获取,避免重复拉取和计算
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, time as dt_time
from pathlib import Path

import polars as pl
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.indicators.pipeline import filter_halt_days, run_pipeline
from app.market_time import cn_today
from app.parquet import parquet_glob
from app.services import index_sync, instrument_sync, kline_sync
from app.services import preferences as _prefs
from app.tickflow.capabilities import Cap, CapabilitySet
from app.tickflow.pools import get_pool
from app.tickflow.repository import KlineRepository

logger = logging.getLogger(__name__)

ProgressCb = Callable[..., None]


def _prune_partial_enriched_partitions(daily_dir: Path, enriched_dir: Path) -> list[str]:
    """删除 symbol 覆盖不完整的 enriched 日期分区, 返回被删的日期 (#223)。

    自选实时路径会在全市场 enriched 生成前提前创建当日分区 (只有几只自选),
    仅按日期目录计数比较会把它误判为完整分区而跳过计算, 造成日K缺失与
    均线错误。按与加工相同的停牌过滤口径检查 symbol 覆盖, 不能直接比较
    行数: 正常剔除停牌记录会让 enriched 少行, 导致每次管道都删除重算。
    删除后 run_pipeline(new_dates_only=True) 会把它们当"新日期"全市场补齐。
    daily 同日分区不存在 (今日日K尚未同步) 时不处理, 留给当日正常流程。
    """
    import shutil

    pruned: list[str] = []
    for part in enriched_dir.glob("date=*"):
        daily_part = daily_dir / part.stem
        if not daily_part.exists():
            continue
        try:
            expected: set[str] = set()
            # 每次只读单文件的停牌判定列, 不加载全历史或指标宽表。
            for path in daily_part.glob("*.parquet"):
                schema = pl.scan_parquet(path, glob=False).collect_schema()
                if not {"symbol", "open", "high"}.issubset(schema):
                    raise ValueError("daily 缺少 symbol/open/high, 无法判断有效标的覆盖")
                columns = [c for c in ("symbol", "open", "high", "volume", "amount") if c in schema]
                daily = pl.read_parquet(path, glob=False, columns=columns)
                expected.update(filter_halt_days(daily)["symbol"].drop_nulls().to_list())
            actual: set[str] = set()
            for path in part.glob("*.parquet"):
                actual.update(pl.read_parquet(path, glob=False, columns=["symbol"])["symbol"].drop_nulls().to_list())
        except Exception as e:
            logger.warning("enriched 覆盖检查跳过 %s, 保留分区: %s", part.name, e)
            continue
        if expected - actual:
            shutil.rmtree(part, ignore_errors=True)
            pruned.append(part.stem.split("=")[1])
    return pruned


def _prune_stale_price_partitions(
    daily_dir: Path, enriched_dir: Path, max_dates: int = 5
) -> list[str]:
    """删除收盘价与官方日线不一致的 enriched 日期分区。

    实时 flush 写入的当日分区行数与 daily 相同, 但收盘价可能停留在收盘集合
    竞价前的快照 (实测: TickFlow 实时端点收盘后仍长期返回旧价, 3392/5554 只
    股票当日收盘价与官方日线不符), #223 的行数校验识别不到。对最近若干交易日
    做值级比对: enriched.raw_close 与 daily.close 任一标的差超过半个最小报价
    单位即删分区, 由后续增量重算按官方日线全市场重建。
    """
    import shutil

    common = sorted(
        (
            p.stem.split("=", 1)[1]
            for p in enriched_dir.glob("date=*")
            if (daily_dir / p.stem).exists()
        ),
        reverse=True,
    )[:max_dates]
    pruned: list[str] = []
    for ds in common:
        try:
            daily = pl.read_parquet(
                parquet_glob(daily_dir / f"date={ds}", "*.parquet"), columns=["symbol", "close"]
            )
            enr = pl.read_parquet(
                parquet_glob(enriched_dir / f"date={ds}", "*.parquet"), columns=["symbol", "raw_close"]
            )
        except Exception:
            continue  # 列缺失/不可读 → 交给既有完整性检查兜底
        joined = enr.join(daily, on="symbol", how="inner").drop_nulls()
        if joined.is_empty():
            continue
        bad = joined.filter((pl.col("raw_close") - pl.col("close")).abs() > 0.005)
        if not bad.is_empty():
            shutil.rmtree(enriched_dir / f"date={ds}", ignore_errors=True)
            pruned.append(ds)
    return pruned


class PipelineStageError(RuntimeError):
    """管道有阶段软失败(数据可能陈旧)时抛出, 让上层 job_store 把任务标记为 failed。

    这些阶段单独 try/except 吞掉异常以不中断整条管道, 但一旦失败即代表对应数据陈旧。
    抛出前进度协议已走完(done/100), 故前端进度条正常收尾, 仅终态如实反映为 failed ——
    不再"部分失败却报成功"。
    """

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("盘后管道部分阶段失败: " + "; ".join(errors))


def _noop(stage: str, pct: int, msg: str, **kwargs) -> None:  # noqa: ARG001
    pass


def _invalidate(table: str | None = None) -> None:
    """stage 写完调用,让 /api/data/status 只重算被影响的那张表。"""
    from app.api.data import invalidate_data_cache, invalidate_storage_only
    invalidate_data_cache(table)
    if table is not None:
        # 单 stage 写入同样改变了 storage 文件统计 (文件数/大小)，需一并清 storage
        # 缓存；否则 pipeline 在兜底 _invalidate(None) (见 deploy 终态) 之前失败时，
        # storage 面板最多陈旧 _STORAGE_TTL(900s)。
        # table=None 时 invalidate_data_cache 已含 storage，无需重复。
        invalidate_storage_only()


def _resolve_universe(capset: CapabilitySet, repo=None) -> list[str]:
    """解析标的池 — 本地 instruments 维表 + 自选 (单一来源, 无池兜底)。

    不再拉 CN_Equity_A 池: 其 universe 匹配曾错配到 Expired 变体、触发
    SW1 行业聚合兜底, 产出 4224 只的残缺池。维表由盘后管道 Step 0 先同步,
    这里只读 parquet; 维表缺失时仅剩自选, 宁缺毋假 (不塞演示标的),
    由上游按空池结果如实呈现。

    repo 传入时过滤自选里的指数 symbol (指数日K走独立 kline_index_* 存储,
    进股票池会污染 kline_daily/kline_minute)。ETF 刻意保留 (既有行为)。
    """
    base: set[str] = set(get_pool("watchlist"))
    inst_path = Path(settings.data_dir) / "instruments" / "instruments.parquet"
    if inst_path.exists():
        try:
            inst = pl.read_parquet(inst_path, glob=False, columns=["symbol"])
            base.update(inst["symbol"].to_list())
        except Exception as e:  # noqa: BLE001
            logger.warning("instruments 维表读取失败, 标的池仅剩自选: %s", e)
    else:
        logger.warning("instruments 维表缺失, 标的池仅剩自选 %d 只", len(base))
    if repo is not None:
        base -= set(repo.get_index_symbol_set())
    return sorted(base)


def run_instruments_sync(repo: KlineRepository) -> dict:
    """盘前同步个股维表。

    维表含当日涨跌停价 (limit_up/down), 同步完成后刷新 enriched 内存缓存,
    确保跨天后连板梯队/策略等读到的是基于最新维表的数据 (而非前一交易日残留)。
    """
    rows = instrument_sync.sync_instruments(repo.store.data_dir)
    _refresh_instruments_view(repo)
    _invalidate("instruments")
    # 维表更新后重建 enriched 缓存 (clear + refresh, 与设置页「清理并刷新」同等效果)
    if rows > 0:
        repo.clear_cache()
        repo.refresh_cache()
    return {"instruments_rows": rows}


def _etf_daily_sync_start(
    today: _date,
    enriched_dates: list[str],
    daily_dates: list[str],
) -> _date:
    """ETF 日K本轮取数起点。缺口驱动, 不是「每次都从最早历史重拉」。

    2026-11-11 实测: 19:00 那轮总共 69 分钟, 其中 57m46s(83%) 是 ETF 日K回填,
    182 个取数窗口、249 万行, 单批 20-24 秒; 5457 个分区的 mtime 每晚被刷一遍。
    原因就是旧写法 `min(earliest_point, today-365)`: earliest_point 是库里最早的
    那个分区(2004-03-22), 于是起点恒等于 2004, 每晚重拉 22 年历史。

    正确语义只有两条:

    - 历史已够 1 年 → 从**已有分区里更靠前的那个末日**往后补。`append_etf_daily`
      是 merge 语义, 与末日重叠是幂等的, 顺带修掉末日的残缺行;
    - 历史不足 1 年(新装/换库) → 才回补到 1 年前。

    中间的历史空洞不归这里管 —— 那是完整性扫描(`etf_stale_day`)的职责,
    在这里顺手扫全历史只会把每晚的固定开销放大 80%。
    """
    from datetime import date as _date_t
    from datetime import timedelta as _td_t

    min_start = today - _td_t(days=365)
    if not enriched_dates and not daily_dates:
        # 完全空库: 回补至少 3 年 (二开保留, 上游为 1 年)
        return today - _td_t(days=365 * 3)

    # 「历史有多老」要看两张表里**最早**的那个分区: 只看其中一张会在另一张被
    # 清理过时误判成「历史不足」, 于是每晚做一次 1 年回填。
    firsts = [_date_t.fromisoformat(d[0]) for d in (enriched_dates, daily_dates) if d]
    if min(firsts) > min_start:
        # 历史不满 1 年(新装/换库): 从 1 年前开始补齐
        return min_start

    # 历史够用: 从两张表里更靠前的末日续传 (enriched 落后 raw daily 时补中间段)
    lasts = [_date_t.fromisoformat(d[-1]) for d in (enriched_dates, daily_dates) if d]
    return min(lasts)


def run_now(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
    override_start_date: _date | None = None,
    override_symbols: list[str] | None = None,
    trigger: str = "manual",
    state_day: _date | None = None,
) -> dict:
    """立即执行一次盘后管道,支持进度回调。

    跳过的 stage **不 emit**,避免前端把"无 capability"的卡片错误标记为 active/done。
    result 里带 skipped_stages 列表供前端展示。

    override_start_date: 传入时强制走 batch 拉取分支,用该日期作为日K/除权/指数的
        拉取起点(到今天),用于「数据修正/补数据」场景。None 时走原有自动判定逻辑。
    override_symbols: 数据修正时只重拉这些股票的日K (issue #514: 修复只补坏标的,
        不再全市场重拉)。None = 全标的池。仅作用于日K (kline_daily) 阶段;
        ETF/指数族沿用各自的全量口径。

    trigger: 触发来源 ("cron" / "retry" / "manual" / "repair"), 只用于状态留痕。

    **本函数自己登记 `pipeline_state`, 不依赖调用方。** 2026-11-10 那一夜
    11-10 的数据在 23:23 就已入库, 但 `core_ready` 一直报 False —— 因为写状态
    只挂在调度路径的 `on_result` 上, 而 `/api/pipeline/run` 和 `repair_daily`
    直接调 run_now, 没有 on_result。于是「手动跑成功」反而让状态保持未就绪,
    凌晨继续按未就绪补跑, 白让掉两个调度槽位。状态是管道的产物, 不该由调用方
    负责转述。
    """
    emit = on_progress or _noop
    skipped: list[str] = []
    # 阶段软失败累积: 下列阶段 try/except 吞异常以不中断管道, 但失败即代表数据可能陈旧。
    # 管道末尾若非空则抛 PipelineStageError, 让任务终态如实标记为 failed(而非误报成功)。
    stage_errors: list[str] = []

    # Step 0: 先同步个股维表, 再解析标的池 — 确保标的池基于最新 instruments
    emit("sync_instruments", 2, "同步个股维表…")
    inst_rows = instrument_sync.sync_instruments(repo.store.data_dir)
    if inst_rows > 0:
        _refresh_instruments_view(repo)
    emit("sync_instruments", 8, f"个股维表同步完成,{inst_rows} 只标的")
    _invalidate("instruments")

    emit("resolve_universe", 9, "解析标的池…")
    universe = _resolve_universe(capset, repo)
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")

    # Step 1: 日 K 同步
    #   override_start_date 传入 → 强制 batch 拉取 [override_start_date ~ today] (数据修正)
    #   付费档 + 今天有数据 → 实时行情接口拉一次覆写（1请求全市场）
    #   有历史数据 → batch K-line API 补齐缺口
    #   无任何数据 → batch K-line API 拉首次 1 年
    from datetime import date as _date
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    latest_daily = repo.latest_daily_date()
    # 管道「今天」必须是北京日期: 美西主机 15:35 北京时间仍是本地昨天,
    # date.today() 会把昨日日K当成已齐, 当日官方收盘价永远拉不进来。
    today = cn_today()
    today_exists = latest_daily and latest_daily >= today
    new_daily_days = 0

    # 完整性自愈: 检测最近交易日的盘中快照/缺口 (盘中停机后次日开实时会留下
    # 中午快照, 而下方"今天已有数据→只刷今天"分支会让它永久留存)。
    # 命中 → 本次管道放弃实时覆写分支, 降级为从最早坏日起的范围拉取。
    integrity_issues: list = []
    stale_day: _date | None = None
    etf_stale_day: _date | None = None
    index_stale_day: _date | None = None
    if override_start_date is None:
        try:
            from app.services import data_integrity
            integrity_issues = data_integrity.scan_recent_integrity(
                repo.store.data_dir, today=today,
            )
            integrity_issues = [i for i in integrity_issues if i.table in data_integrity.active_daily_tables()]
            integrity_issues = data_integrity.pending_issues(integrity_issues)
            if integrity_issues:
                stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_daily",))
                etf_stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_etf_daily",))
                index_stale_day = data_integrity.earliest_issue_day(integrity_issues, ("kline_index_daily",))
                logger.warning(
                    "integrity: 检测到 %d 个不完整分区(%s), 本次管道改走范围拉取修复",
                    len(integrity_issues), data_integrity.describe_issues(integrity_issues),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("integrity scan failed (soft, 按无坏数据处理): %s", e)
            integrity_issues = []
    # 日K范围拉取的起点(分支3补缺口/分支4首次/数据修正); 实时增量/跳过时为 None。
    # 供 Step 1.5 除权因子回溯范围对齐: 范围拉取→用日K范围, 非范围→最近N天兜底。
    daily_range_start: _date | None = None

    # A 股日K拉取开关(默认开);关闭时跳过日K同步,保留已有数据。
    # 数据修正(override_start_date)时即使关闭开关也强制拉取 — 修正就是来补数据的。
    pull_a_share = _prefs.get_pipeline_pull_a_share()
    if not pull_a_share and not override_start_date:
        emit("sync_daily", 45, "已跳过 A 股日K同步(拉取内容未勾选)")
        logger.info("sync_daily: skipped (pipeline_pull_a_share=False)")
    elif override_start_date:
        # 数据修正: 强制用传入日期作起点 batch 拉取, 忽略实时行情覆写分支。
        start_date = override_start_date
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] repair/override", start_date, today)

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        # 完整性修复带了坏 symbol 清单时只拉这些标的 (issue #514);
        # 单票失败也要上浮 (failed_out), 不能只留 WARNING。
        symbols_for_repair = list(override_symbols) if override_symbols else universe
        repair_failed_symbols: list[str] = []
        written_daily = kline_sync.sync_and_persist_daily_batch(
            symbols_for_repair, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time()),
            end_date=_dt.combine(today, _dt.min.time()),
            on_chunk_done=_daily_chunk_progress,
            failed_out=repair_failed_symbols,
        )
        if override_symbols:
            emit("sync_daily", 45,
                 f"日K 完成(定向修复 {len(symbols_for_repair)} 只, 失败 {len(repair_failed_symbols)} 只)")
        else:
            gap_days = (today - start_date).days
            new_daily_days = gap_days
            emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天, 写入 {written_daily} 行")
        logger.info(
            "sync_daily: [%s ~ %s] done, symbols=%d(%s) failed=%d, written_daily=%d rows",
            start_date, today, len(symbols_for_repair),
            "targeted" if override_symbols else "universe",
            len(repair_failed_symbols), written_daily,
        )
        if repair_failed_symbols:
            preview = ", ".join(repair_failed_symbols[:10])
            more = "" if len(repair_failed_symbols) <= 10 else f" 等 {len(repair_failed_symbols)} 只"
            stage_errors.append(f"日K修复有 {len(repair_failed_symbols)} 只标的拉取失败: {preview}{more}")
    elif (
        today_exists
        and stale_day is None
        and capset.has(Cap.QUOTE_POOL)
        and _prefs.get_daily_data_provider() == "tickflow"
    ):
        # 付费档:今天有数据(QuoteService 已落盘)→ 实时行情覆写,确保最新。
        # stale_day 非空时禁用本分支: "只刷今天"会让停机日的盘中快照永久留存,
        # 降级到下方 batch 路径从坏日起重拉。
        # free/none 档无 quote.pool 能力,即便今天已有数据(如从 expert 降级),
        # 也降级到下方 batch 路径刷新,避免调用无权限的实时行情接口。
        emit("sync_daily", 12, f"获取日K [{today} ~ {today}] 实时行情…")
        written_daily = kline_sync.sync_daily_by_quotes(repo)
        new_daily_days = 1
        emit("sync_daily", 45, f"日K 完成,{written_daily} 只标的")
        logger.info("sync_daily: [%s ~ %s] live quotes, %d symbols", today, today, written_daily)
    elif latest_daily or stale_day:
        # 有历史 → batch 补齐缺口。
        # 也覆盖"今天已有数据但无实时行情权限(free/none)"的降级场景:
        #   此时 start_date = latest_daily = today,batch 刷新当天日K。
        # 完整性修复场景: start_date = min(本地最新日, 最早坏日) —
        #   today_exists 时 latest_daily=今天, 不取 min 会漏掉坏日。
        start_date = min(d for d in (latest_daily, stale_day) if d is not None)
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] %s", start_date, today,
                    "refresh today" if today_exists else "gap fill")

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time()),
            end_date=_dt.combine(today, _dt.min.time()),
            on_chunk_done=_daily_chunk_progress,
        )
        gap_days = (today - start_date).days
        new_daily_days = gap_days
        emit("sync_daily", 45, f"日K 完成,覆盖 {gap_days} 天, 写入 {written_daily} 行")
        logger.info(
            "sync_daily: [%s ~ %s] done, %d days, written_daily=%d rows",
            start_date, today, gap_days, written_daily,
        )
    else:
        # 首次：无任何数据 → batch 拉 1 年
        start_date = today - _td(days=365)
        daily_range_start = start_date
        emit("sync_daily", 12, f"获取日K [{start_date} ~ {today}]…")
        logger.info("sync_daily: [%s ~ %s] initial fetch", start_date, today)

        def _daily_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_daily", 12 + int(33 * cur / tot),
                 f"日K 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_daily = kline_sync.sync_and_persist_daily_batch(
            universe, repo, capset,
            start_date=_dt.combine(start_date, _dt.min.time()),
            end_date=_dt.combine(today, _dt.min.time()),
            on_chunk_done=_daily_chunk_progress,
        )
        new_daily_days = 365
        emit("sync_daily", 45, "日K 完成")
        logger.info("sync_daily: [%s ~ %s] done", start_date, today)
    _invalidate("daily")

    # 历史缺口修补: **必须放在当日日K同步之后**, 且**尽力而为**。
    #
    # 2026-11-10 事故: 这一步原来在 run_now 最前面、无 try 包裹。一次针对
    # 2026-05-04 的 ETF 修补抛 ValueError, 整个 run_now 立刻中止 —— 当日日K /
    # enriched / 分钟 / regime 全部没跑, 且每小时的补跑都在同一处再炸, 12 个
    # 调度槽位失败 10 次, 11-10 的收盘数据晚了一天才入库。
    #
    # 修补的是历史, 当日行情才是新鲜度最高、优先级最高的数据。历史补不回来
    # 只能让历史继续缺, 不能让今天也缺。所以:
    #   - 顺序后移: 先确认当日数据源是通的, 再花时间修历史;
    #   - 失败只 WARN + 计数, 记进 result["repair_failures"], 不进 stage_errors
    #     (进了就会在管道末尾抛 PipelineStageError → job 标 failed, 又变成
    #     「历史缺口让今天显示失败」的同一种错觉);
    #   - 中断 (JobCancelledError) 不吞, 让取消语义照常生效。
    repair_failures: list[str] = []
    try:
        from app.services.integrity_check import repair_known_data
        repair_known_data(repo, capset, on_progress=emit)
    except Exception as e:  # noqa: BLE001 — 历史修补失败不得阻断当日数据
        repair_failures.append(f"{type(e).__name__}: {e}")
        logger.warning(
            "repair_known_data failed (soft, 当日数据不受影响): %s: %s",
            type(e).__name__, e, exc_info=True,
        )

    # 完整性修复时删除股票 enriched 的坏分区: 增量重算只算 enriched 里不存在
    # 的日期, 盘中快照日分区已存在(虽是错的), 不删永远不会被重算。删除后
    # Step 2 把这些日期当"新日期"重算 (剩余分区最近 60 天做历史前缀, 窗口 ≤5 天回看充足)。
    repair_start = override_start_date if override_start_date is not None else stale_day
    if repair_start is not None:
        try:
            from app.services.data_integrity import prune_enriched_partitions
            pruned = prune_enriched_partitions(
                repo.store.data_dir, repair_start, "kline_daily_enriched",
            )
            if pruned:
                logger.info("integrity: 已删除 %d 个待重算的 enriched 分区 (≥ %s)", pruned, repair_start)
        except Exception as e:  # noqa: BLE001
            logger.warning("enriched prune failed (soft): %s", e)


    # 单标的新鲜度: 全局 max(date) 会被任一有今日数据的标的"拉高", 掩盖停牌/复牌/
    # 一直拉失败而掉队的个股缺口(全局判据只刷"今天", 永不回补掉队标的的历史缺口)。
    # 这里检测并**可见化**(WARNING + 计入结果), 让掉队标的不再隐形。
    # (自动回补暂不做 —— 需带退市判定, 否则对已退市标的每轮空拉浪费 API 额度。)
    lagging_symbols: list[str] = []
    if pull_a_share and latest_daily:
        try:
            lagging_symbols = repo.symbols_lagging(today, min_gap_days=3)
            if lagging_symbols:
                logger.warning("日K新鲜度: %d 只标的落后 >3 日 (停牌/退市/拉取失败; 样例: %s)",
                               len(lagging_symbols), lagging_symbols[:10])
        except Exception as e:  # noqa: BLE001
            logger.warning("laggard detection failed: %s", e)
            stage_errors.append(f"laggard detection: {e}")

    # Step 1.5: 同步除权因子 — 范围与日K拉取方式对齐
    #   日K范围拉取(补缺口/首次) → 除权用日K范围 [daily_range_start, now]
    #     首次会覆盖整个日K区间内的历史除权事件; 补缺口天然只增量(起点=latest_daily≈昨天)
    #   日K实时增量/跳过(分支2/分支1) → 除权兜底拉最近 30 天, 补可能遗漏的新除权
    #     (这两类分支不拉历史日K, 除权不能用日K范围, 只能兜底最近几日)
    written_adj = 0
    affected_symbols: list[str] = []
    adj_provider = _prefs.get_adj_factor_provider()
    can_sync_adj = capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"
    if can_sync_adj:
        from datetime import datetime, timedelta
        adj_end = datetime.now()
        if daily_range_start is not None:
            adj_start = datetime.combine(daily_range_start, datetime.min.time())
        else:
            # 日K实时增量/跳过时, 除权兜底拉最近 N 天, 覆盖周末/长假/停机期间的新除权事件。
            # 15 天: 覆盖春节/国庆最长约10天长假 + 故障恢复缓冲; sync_adj_factor 内部 merge+unique 幂等, 多拉无副作用。
            adj_start = adj_end - timedelta(days=15)
        adj_start_str = adj_start.strftime("%Y-%m-%d")
        adj_end_str = adj_end.strftime("%Y-%m-%d")
        emit("sync_adj", 50, f"获取除权因子 [{adj_start_str} ~ {adj_end_str}]…")
        logger.info("sync_adj: [%s ~ %s] start", adj_start_str, adj_end_str)

        def _adj_chunk_progress(cur: int, tot: int) -> None:
            emit("sync_adj", 50 + int(10 * cur / tot),
                 f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)
        written_adj, affected_symbols = kline_sync.sync_adj_factor(
            universe, repo, capset,
            start_time=adj_start, end_time=adj_end,
            on_chunk_done=_adj_chunk_progress,
        )
        if affected_symbols:
            _refresh_single_view(repo, "adj_factor")
            emit("sync_adj", 60, f"除权因子完成,新增 {len(affected_symbols)} 只个股")
            logger.info("sync_adj: [%s ~ %s] done, %d symbols", adj_start_str, adj_end_str, len(affected_symbols))
        else:
            emit("sync_adj", 60, "除权因子完成,无新增")
            logger.info("sync_adj: [%s ~ %s] no new factors", adj_start_str, adj_end_str)
        _invalidate("adj_factor")
    else:
        skipped.append("sync_adj")
        logger.info("sync_adj skipped: no ADJ_FACTOR capability")

    # Step 2: 计算 enriched
    #   判断策略:
    #     - 首次 (enriched 目录不存在) → 全量
    #     - 往前扩展历史 (新日期 < enriched 已有最早日期) → 全量
    #       前面的除权因子会改变累积因子链,影响后面所有日期的复权价格
    #     - 往后新增日期或已有历史区间内的缺口
    #       → 增量补新区块(所有标的) + 受除权影响个股全日期重算
    #     - 无新日期 + 有新除权因子 → 增量: 只重算受影响个股的全部日期
    #     - 无新日期 + 无变化 → 跳过
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    daily_dir = repo.store.data_dir / "kline_daily"
    daily_days = len(list(daily_dir.glob("date=*"))) if daily_dir.exists() else 0
    prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 部分分区修复 (#223) + 收盘价过期分区修复: 删除被实时合并提前创建、覆盖不全
    # 或收盘价停留在竞价前快照的 enriched 分区, 让下方计数比较与增量计算把它们
    # 重新当新日期处理 (值级比对以官方日线为准, 实时源不纠错也能自愈)
    if enriched_exists:
        partial_pruned = _prune_partial_enriched_partitions(daily_dir, enriched_dir)
        stale_pruned = _prune_stale_price_partitions(daily_dir, enriched_dir)
        pruned_dates = sorted(set(partial_pruned) | set(stale_pruned))
        if pruned_dates:
            logger.warning(
                "compute_enriched: 发现 %d 个异常 enriched 分区 (覆盖不全 %d / 收盘价过期 %d), "
                "已删除待重算: %s",
                len(pruned_dates), len(partial_pruned), len(stale_pruned),
                ", ".join(pruned_dates[:10]),
            )
            enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
            prev_enriched_days = len(list(enriched_dir.glob("date=*"))) if enriched_exists else 0

    # 判断新日期方向: 找 daily 和 enriched 的日期集合做比较
    forward_incremental = False
    backward_extension = False

    if daily_days > prev_enriched_days and enriched_exists:
        daily_dates = sorted(d.stem.split("=")[1] for d in daily_dir.glob("date=*"))
        enriched_dates = sorted(d.stem.split("=")[1] for d in enriched_dir.glob("date=*"))
        earliest_enriched = enriched_dates[0]
        new_dates = set(daily_dates) - set(enriched_dates)
        if new_dates:
            # 有新日期早于 enriched 最早日期 → 往前扩展
            if any(d < earliest_enriched for d in new_dates):
                backward_extension = True
            # 包含中间被删的异常分区; 没有新增末日也必须补算。
            # 往前扩展仍由下方优先走全量分支。
            forward_incremental = True

    def _enriched_batch_progress(cur: int, tot: int) -> None:
        emit("compute_enriched", 65 + int(23 * cur / tot),
             f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    if not enriched_exists or backward_extension:
        # 首次 或 往前扩展 → 全量
        emit("compute_enriched", 65, "全量计算 enriched…")
        logger.info("compute_enriched: full rebuild (first=%s, backward=%s, daily=%d, enriched=%d)",
                    not enriched_exists, backward_extension, daily_days, prev_enriched_days)
        written_enriched = run_pipeline(on_batch_done=_enriched_batch_progress)
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: full rebuild done, %d days", new_enriched_days)
    elif forward_incremental:
        # 往后新增日期: 增量补新区块 + 受影响个股全日期重算
        symbols_to_recompute = list(set(affected_symbols)) if affected_symbols else []
        emit("compute_enriched", 65,
             f"增量计算 enriched (新日期 + {len(symbols_to_recompute)} 只个股重算)…"
             if symbols_to_recompute else "增量计算 enriched (新日期)…")
        logger.info("compute_enriched: forward incremental, %d symbols to recompute",
                    len(symbols_to_recompute))
        written_enriched = run_pipeline(
            new_dates_only=True,
            symbols=symbols_to_recompute or None,
            on_batch_done=_enriched_batch_progress,
        )
        new_enriched_days = len(list(enriched_dir.glob("date=*")))
        emit("compute_enriched", 88, f"enriched 完成,覆盖 {new_enriched_days} 天")
        logger.info("compute_enriched: forward incremental done, %d days", new_enriched_days)
    elif affected_symbols:
        # 无新日期,仅除权因子变更 → 只重算受影响个股的全部日期
        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected_symbols)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental, %d symbols", len(affected_symbols))
        written_enriched = run_pipeline(symbols=affected_symbols, on_batch_done=_enriched_batch_progress)
        emit("compute_enriched", 88, f"enriched 完成,{len(affected_symbols)} 只个股")
    else:
        written_enriched = 0
        logger.info("compute_enriched: skip (no new daily, no adj_factor changes)")
    _refresh_single_view(repo, "kline_enriched")
    _invalidate("enriched")

    # Step 2.1: 数据充足性可见化 (#303) — 空库首跑/仅当日实时覆写 1 天的库,
    # 均线/动量/量比等指标暖机不足, 管道各 stage 都"成功"但策略会静默全 0。
    enriched_total_days = warn_if_enriched_too_thin(repo.store.data_dir)

    # Step 2.3: 指数 / ETF 同步 — 物理分开存储；ETF 可复权，指数不复权。
    written_index_daily = 0
    written_etf_daily = 0
    index_count = 0
    etf_count = 0
    etf_adj_symbols = 0
    pull_index = _prefs.get_pipeline_pull_index()
    pull_etf = _prefs.get_pipeline_pull_etf()

    from app.data_providers import custom as custom_sources
    daily_provider = _prefs.get_daily_data_provider()
    daily_allowed = capset.has(Cap.KLINE_DAILY_BATCH) or (
        daily_provider != "tickflow" and custom_sources.provider_has_dataset(daily_provider, "daily")
    )
    if daily_allowed and (pull_index or pull_etf):
        _types = []
        if pull_index:
            _types.append("指数")
        if pull_etf:
            _types.append("ETF")
        emit("sync_index", 88, f"同步{'+'.join(_types)}日K…")
        # 子阶段进度分配: 88.0(开始) → 89.0(完成), 指数占前半, ETF 占后半
        try:
            if pull_index:
                emit("sync_index", 88, "同步指数维表…")
                index_count = index_sync.sync_index_instruments(repo, pull_index=True, pull_etf=False)
                emit("sync_index", 88, f"指数维表完成,{index_count} 只")
                index_dir = repo.store.data_dir / "kline_index_enriched"
                index_dates = sorted(
                    d.name[5:] for d in index_dir.glob("date=*")
                    if d.is_dir() and d.name.startswith("date=")
                ) if index_dir.exists() else []
                # 数据修正模式下用传入起点; 否则用本地指数最新日期补到今天;
                # 完整性修复时起点再提前到最早坏日 (实时写过今天的指数分区时,
                # "最新日期=今天"会让停机日的快照/缺口永久留存)
                if override_start_date:
                    index_start = override_start_date
                else:
                    index_start = _date.fromisoformat(index_dates[-1]) if index_dates else today - _td(days=365)
                if index_stale_day is not None and index_start > index_stale_day:
                    index_start = index_stale_day

                def _index_chunk(cur: int, tot: int) -> None:
                    emit("sync_index", 88, f"指数日K批次 {cur}/{tot}",
                         stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                written_index_daily = index_sync.sync_and_persist_index_daily(
                    repo,
                    capset,
                    start_date=_dt.combine(index_start, _dt.min.time()),
                    end_date=_dt.combine(today, _dt.min.time()),
                    on_chunk_done=_index_chunk,
                )
                emit("sync_index", 88, f"指数日K完成,{written_index_daily} 行")
                _invalidate("index_instruments")
                _invalidate("index_daily")
                _invalidate("index_enriched")

            if pull_etf:
                emit("sync_index", 88, "同步 ETF 维表…")
                etf_count = index_sync.sync_etf_instruments(repo)
                emit("sync_index", 88, f"ETF 维表完成,{etf_count} 只")
                etf_symbols: list[str] = []
                etf_inst = repo.get_etf_instruments()
                if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
                    etf_symbols = sorted(set(etf_inst["symbol"].to_list()))
                if etf_symbols and capset.has(Cap.ADJ_FACTOR):
                    try:
                        emit("sync_index", 88, "同步 ETF 除权因子…")
                        from datetime import datetime, timedelta
                        adj_end = datetime.now()
                        adj_path = repo.store.data_dir / "adj_factor_etf" / "all.parquet"
                        # 首次无文件/文件空 → 全量回补 (本地契约: ETF 日K 首次空
                        # 回补 3 年, 一年窗口会漏掉窗口外除权 → 前复权价错;
                        # 因子表极小, 全量代价可接受)。已有文件 → 走上游助手从最新事件日续拉。
                        history_start = datetime(2004, 1, 1)
                        adj_start = index_sync.etf_adj_factor_window_start(adj_path, history_start)
                        _, affected_etfs = index_sync.sync_etf_adj_factor(
                            etf_symbols,
                            repo,
                            capset,
                            start_time=adj_start,
                            end_time=adj_end,
                        )
                        etf_adj_symbols = len(affected_etfs)
                        emit("sync_index", 88, f"ETF 除权因子完成,{etf_adj_symbols} 只")
                    except Exception as e:  # noqa: BLE001
                        logger.warning("ETF adj_factor skipped: %s", e)
                        stage_errors.append(f"ETF adj_factor: {e}")
                etf_dir = repo.store.data_dir / "kline_etf_enriched"
                etf_dates = sorted(
                    d.name[5:] for d in etf_dir.glob("date=*")
                    if d.is_dir() and d.name.startswith("date=") and len(d.name) == 15
                ) if etf_dir.exists() else []
                # 数据修正 (override_start_date) 时强制用传入起点 —— 上游 v0.3.24 语义,
                # 修正就是来补数据的, 不得被下面的"覆盖不足则回补"逻辑改写。
                if override_start_date is not None:
                    etf_start = override_start_date
                elif etf_stale_day is not None:
                    # 已知坏分区: 精准从最早坏日开始。
                    # 必须先于下面的「覆盖不足 1 年则回补」判定 —— 否则回补会把起点
                    # 拉到一年前 (更早), 后续 `etf_start > etf_stale_day` 的前移条件
                    # 永不成立, 修复场景退化成盲扫一年 (2253 只 ETF 全量重拉)。
                    etf_start = etf_stale_day
                else:
                    # 二开保留: 同时看 raw daily 的最早/最晚分区, 判断「历史够不够 1 年」。
                    etf_daily_dir = repo.store.data_dir / "kline_etf_daily"
                    etf_daily_dates = sorted(
                        d.name[5:] for d in etf_daily_dir.glob("date=*")
                        if d.is_dir() and d.name.startswith("date=") and len(d.name) == 15
                    ) if etf_daily_dir.exists() else []
                    etf_start = _etf_daily_sync_start(today, etf_dates, etf_daily_dates)
                # 同指数: 完整性修复时把 ETF 起点提前到最早坏日
                if etf_stale_day is not None and etf_start > etf_stale_day:
                    etf_start = etf_stale_day

                def _etf_chunk(cur: int, tot: int) -> None:
                    emit("sync_index", 88, f"ETF 日K批次 {cur}/{tot}",
                         stage_pct=int(100 * cur / tot) if tot else 100, skip_log=cur < tot)

                written_etf_daily = index_sync.sync_and_persist_etf_daily(
                    repo,
                    capset,
                    start_date=_dt.combine(etf_start, _dt.min.time()),
                    end_date=_dt.combine(today, _dt.min.time()),
                    on_chunk_done=_etf_chunk,
                )
                emit("sync_index", 88, f"ETF 日K完成,{written_etf_daily} 行")
                _invalidate("etf_instruments")
                _invalidate("etf_daily")

            repo.refresh_index_views()
            emit(
                "sync_index",
                89,
                f"同步完成,指数 {index_count} 只/{written_index_daily} 行, ETF {etf_count} 只/{written_etf_daily} 行"
                + (f", ETF复权 {etf_adj_symbols} 只" if etf_adj_symbols else ""),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("sync_index/etf failed: %s", e)
            emit("sync_index", 89, f"指数/ETF同步失败:{e}")
            stage_errors.append(f"index/etf sync: {e}")
    else:
        skipped.append("sync_index")

    # Step 2.4: 日K扩展字段 (pre_close/pct_chg/pe_ttm/pb/total_mv…) 增量回补
    # 补 kline_daily_ext / kline_etf_daily_ext 当日分区。
    #
    # 写入方只有 AxData: 从 `daily` 宽表按日窗口一次取全 (2026-11-10 起默认,
    # 2026-11-13 起唯一合法值 —— LGDB 逐标的回补分支已随工具一起删除)。
    #
    # **刻意不进 stage_errors**(2026-10-23 用户定): 扩展字段是"锦上添花", 缺了
    # 页面/实时行情/策略主链路都照常工作(读取端只在显式传 ext_columns 时才 JOIN)。
    # 若把它计入 stage_errors, 整个管道会抛 PipelineStageError → job 终态 failed,
    # 反过来让用户误以为"数据没同步成", 从而不敢用实时功能。故这里只 WARNING + 计数。
    ext_backfill_rows = 0
    ext_backfill_error = None
    try:
        from app.services import preferences
        _ext_source = preferences.get_daily_ext_source()
        from app.services.axdata_daily_ext import export_day
        # data_dir 在 DataStore 上, 不在 KlineRepository 上。写错会在下面的
        # except 里被吞成「扩展字段跳过」, 看着像上游没数据 —— 加测试钉住。
        _ext_written = export_day(today, data_dir=repo.store.data_dir)
        ext_backfill_rows = int(sum(_ext_written.values()))
        if ext_backfill_rows:
            # 有效缓存键只有 daily/enriched/etf_daily/etf_enriched 等 (见 api/data._table_cache),
            # 写 "daily_ext" 会被静默跳过。ext 与 daily 同源, 清 daily 即可。
            _invalidate("daily")
            _invalidate("etf_daily")
        emit("sync_ext", 90, f"日K扩展字段完成({_ext_source}),{ext_backfill_rows} 行")
    except Exception as e:  # noqa: BLE001 — 扩展字段失败不阻断管道
        ext_backfill_error = str(e)[:200]
        logger.warning("日K扩展字段回补失败(不影响看盘/实时): %s", e)
        emit("sync_ext", 90, f"日K扩展字段跳过:{ext_backfill_error}")

    # Step 2.5: 分钟 K 同步(可选) — 未启用或无 capability 时静默跳过(不 emit)
    from app.services import preferences
    minute_on = preferences.get_minute_sync_enabled()
    minute_days = preferences.get_minute_sync_days()
    written_minute = 0
    # 门控口径与 api/kline._minute_allowed 一致: TickFlow 需 KLINE_MINUTE_BATCH
    # 能力; 自定义源声明 minute 数据集即放行 (resolver 异常按降级 TickFlow 处理)。
    _, minute_fallback, _minute_resolve_err = kline_sync._resolve_minute_provider(
        preferences.get_minute_data_provider()
    )
    minute_allowed = (not minute_fallback) or capset.has(Cap.KLINE_MINUTE_BATCH)
    if minute_on and minute_allowed:
        minute_start = today - _td(days=minute_days)
        emit("sync_minute", 90, f"获取分钟K [{minute_start} ~ {today}]…")
        logger.info("sync_minute: [%s ~ %s] start", minute_start, today)
        minute_symbols = _resolve_minute_symbols(capset, repo)
        def _minute_chunk_progress(cur: int, tot: int, seg_label: str = "") -> None:
            emit("sync_minute", 90 + int(3 * cur / tot),
                 f"分钟K 批次 {cur}/{tot}" + (f" [{seg_label}]" if seg_label else ""),
                 stage_pct=int(100 * cur / tot), skip_log=True)
        written_minute = kline_sync.sync_and_persist_minute(
            minute_symbols, repo, capset, days=minute_days,
            on_chunk_done=_minute_chunk_progress,
        )
        minute_cover_days = len(repo.list_minute_dates(minute_start, today))
        emit("sync_minute", 93, f"分钟K完成,覆盖 {minute_cover_days} 天")
        logger.info("sync_minute: [%s ~ %s] done, %d days", minute_start, today, minute_cover_days)
        _invalidate("minute")
    else:
        skipped.append("sync_minute")
        if minute_on:
            logger.info("sync_minute skipped: minute provider has no capability/dataset")
        else:
            logger.info("sync_minute skipped: user disabled")


    # ETF 分钟 K 同步(默认关闭) — 按需开启, 写入独立 kline_etf_minute 目录
    etf_minute_on = preferences.get_etf_minute_sync_enabled()
    written_etf_minute = 0
    if etf_minute_on and capset.has(Cap.KLINE_MINUTE_BATCH):
        emit("sync_minute", 93, "获取 ETF 分钟K…")
        etf_inst = repo.get_etf_instruments()
        if not etf_inst.is_empty() and "symbol" in etf_inst.columns:
            etf_minute_symbols = sorted(set(etf_inst["symbol"].to_list()))
            if etf_minute_symbols:
                def _etf_minute_chunk(cur: int, tot: int, seg_label: str = "") -> None:
                    emit("sync_minute", 93 + int(3 * cur / tot),
                         f"ETF分钟K 批次 {cur}/{tot}" + (f" [{seg_label}]" if seg_label else ""),
                         stage_pct=int(100 * cur / tot), skip_log=True)
                written_etf_minute = kline_sync.sync_and_persist_minute(
                    etf_minute_symbols, repo, capset, days=5,
                    on_chunk_done=_etf_minute_chunk,
                    asset_type="etf",
                )
                emit("sync_minute", 96, f"ETF分钟K完成,{written_etf_minute} 行")
    else:
        if etf_minute_on:
            logger.info("etf_minute sync skipped: no KLINE_MINUTE_BATCH capability")

    # Step 2.6: 市场环境(regime) 增量计算 — enriched 已就绪后聚合环境指标。
    # 双检测(缺口+stale), 自动补算遗漏/被覆写的日。软失败: 不阻断主管道。
    # 默认关闭: regime 是本地聚合计算(非拉取), 首次/regime 表为空时需全量回填
    # 多日, 内存与耗时较高。用户可在数据页「市场环境」卡片设置里开启自动计算,
    # 或直接在该页面点「重算」手动触发(不受此开关影响)。
    regime_days = 0
    from app.services import preferences as _prefs_regime
    if not _prefs_regime.get_pipeline_regime_enabled():
        skipped.append("regime")
        logger.info("compute_regime skipped: user disabled (pipeline_regime_enabled=False)")
    else:
        try:
            emit("compute_regime", 90, "计算市场环境…")
            from app.api.regime import invalidate_regime_cache
            from app.services import regime_builder
            new_regime = regime_builder.compute_regime_incremental(repo, repo.store.data_dir)
            regime_days = new_regime.height if not new_regime.is_empty() else 0
            if regime_days:
                invalidate_regime_cache()
                logger.info("compute_regime: %d days", regime_days)
            emit("compute_regime", 92, f"市场环境 {regime_days} 天")
            # 阶段切换推送监控通知 (软失败, 不影响管道): 末两日阶段不同 = 今日发生切换。
            # 切入退潮/冰点为风险信号, 用 warn 级别; 其余 info。
            if regime_days:
                try:
                    _push_phase_change_alert(repo.store.data_dir)
                except Exception as e:
                    logger.warning("phase change alert failed (soft): %s", e)
        except Exception as e:  # noqa: BLE001
            logger.warning("compute_regime failed (soft): %s", e)
            stage_errors.append(f"compute_regime: {e}")
            skipped.append("regime")

    # Step 2.7: 市场主线(概念/行业涨停梯队聚合) 增量计算 — regime 同开关。
    # 只窄扫连板 >=1 的行, 增量通常 1 天, 开销可忽略。软失败: 不阻断主管道。
    mainline_rows = 0
    if not _prefs_regime.get_pipeline_regime_enabled():
        skipped.append("mainline")
    else:
        try:
            emit("compute_mainline", 93, "计算市场主线…")
            from app.services import market_mainline
            for _kind in ("concept", "industry"):
                rows = market_mainline.compute_mainline_incremental(
                    repo, repo.store.data_dir, kind=_kind
                )
                mainline_rows += rows.height if not rows.is_empty() else 0
            if mainline_rows:
                logger.info("compute_mainline: %d rows", mainline_rows)
            emit("compute_mainline", 94, f"市场主线 {mainline_rows} 行")
        except Exception as e:
            logger.warning("compute_mainline failed (soft): %s", e)
            stage_errors.append(f"compute_mainline: {e}")
            skipped.append("mainline")

    # Step 2.8: 模拟盘结算: 顺延单按当日开盘/收盘撮合 → 除权调整 → 定版净值。
    # 幂等: 重跑同日不会重复成交/二次除权 (订单状态与 corp_action 台账守卫)。
    # 必须在日K/除权同步之后, 才能读到当日 raw OHLC 与因子。核心账务不受
    # 「市场环境」等可选开关控制, 恒运行 (开销可忽略); 软失败不阻断主管道。
    paper_summary: dict = {}
    try:
        emit("paper_settle", 94, "模拟盘结算…")
        from app.strategy import paper as paper_trading
        # 逐账户结算 (账户间订单/台账隔离), 汇总合并供日志与结果展示
        totals = {"filled": 0, "expired": 0, "corp_actions": 0, "nav": None, "accounts": []}
        for acc_id in paper_trading.list_account_ids(repo.store.data_dir):
            s = paper_trading.settle_day(repo.store.data_dir, today.isoformat(), account_id=acc_id)
            totals["filled"] += s.get("filled", 0)
            totals["expired"] += s.get("expired", 0)
            totals["corp_actions"] += s.get("corp_actions", 0)
            if s.get("nav") is not None:
                totals["nav"] = s["nav"]
            totals["accounts"].append({"account": acc_id, **{k: s.get(k) for k in ("filled", "expired", "corp_actions")}})
        paper_summary = totals
        if paper_summary.get("filled") or paper_summary.get("corp_actions"):
            logger.info("paper_settle: %s", paper_summary)
        # 结算成交留痕 (V3): next_open/close 单的成交发生在盘后管道内, 盘中钩子
        # 覆盖不到; 管道无 SSE 广播器, 这里补 alert_store 留痕进监控中心即可见。
        if totals["filled"]:
            try:
                from app.services import alert_store
                settle_events = []
                for acc_id in paper_trading.list_account_ids(repo.store.data_dir):
                    settle_events.extend(paper_trading.day_fill_events(
                        repo.store.data_dir, today.isoformat(), account_id=acc_id))
                if settle_events:
                    alert_store.append_many(repo.store.data_dir, settle_events)
            except Exception as e:
                logger.warning("模拟盘结算成交留痕失败: %s", e)
        emit("paper_settle", 94, "模拟盘结算完成")
    except Exception as e:
        logger.warning("paper_settle failed (soft): %s", e)
        stage_errors.append(f"paper_settle: {e}")

    # Step 3: 刷新视图
    emit("refresh_views", 95, "刷新 DuckDB 视图…")
    _refresh_views(repo)

    emit("done", 100, "完成")
    _invalidate(None)  # 兜底:全清

    result = {
        "universe_size": len(universe),
        "daily_days": new_daily_days,
        "adj_factor_symbols": len(affected_symbols),
        "enriched_days": written_enriched,
        "index_count": index_count,
        "index_daily_rows": written_index_daily,
        "etf_count": etf_count,
        "etf_daily_rows": written_etf_daily,
        "etf_adj_factor_symbols": etf_adj_symbols,
        "minute_rows": written_minute,
        "regime_days": regime_days,
        "mainline_rows": mainline_rows,
        "paper_settle": paper_summary,
        "lagging_symbols": len(lagging_symbols),
        "enriched_total_days": enriched_total_days,
        "integrity_repair_from": repair_start.isoformat() if repair_start else None,
        "integrity_issues": len(integrity_issues),
        "skipped_stages": skipped,
        "ext_backfill_rows": ext_backfill_rows,
        "ext_backfill_error": ext_backfill_error,
        "repair_failures": repair_failures,
        "stage_errors": stage_errors,
    }

    # 修复路径后置校验 (issue #514): 修完必须重扫一遍, 仍有坏分区时如实报失败 —
    # 不再出现「修复自报成功 (integrity_issues 恒 0) 但坏行仍在」的假闭环。
    # 夜间常规管道 (无 override) 不走此逻辑 (它自己开头扫过)。
    if override_start_date is not None:
        try:
            from app.services import data_integrity as _di

            remaining_issues = _di.scan_recent_integrity(repo.store.data_dir, today=today)
            checked_tables = set(_di.active_daily_tables())
            remaining_issues = [i for i in remaining_issues if i.table in checked_tables]
            remaining_issues = _di.pending_issues(remaining_issues)
            if remaining_issues:
                stage_errors.append(
                    f"数据修复后完整性仍不通过: {_di.describe_issues(remaining_issues)}"
                    f" (剩余 {len(remaining_issues)} 个不完整分区;"
                    " 请查看同步日志, 或到 数据→修正数据 手动执行)"
                )
                logger.warning(
                    "integrity: post-repair scan found %d remaining issues: %s",
                    len(remaining_issues), _di.describe_issues(remaining_issues),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("integrity: post-repair scan failed (soft): %s", e)

    # 有阶段软失败: 进度协议已走完(done/100, 前端进度条正常收尾), 但数据可能陈旧,
    # 抛出让上层 job_store 把终态标记为 failed —— 不再"部分失败却报成功"。
    # 状态登记放在抛错之前: 这一轮**确实跑过**, 「跑到哪一步、缺什么」正是排障
    # 最需要的信息, 失败轮次不留痕会让下一次重试失去上下文。
    _record_state(repo, trigger, result, state_day=state_day or today)
    if stage_errors:
        raise PipelineStageError(stage_errors)

    return result


def run_adj_factor_sync(
    repo: KlineRepository,
    capset: CapabilitySet,
    on_progress: ProgressCb | None = None,
) -> dict:
    """独立同步除权因子(数据页单独按钮)。

    与盘后管道 Step 1.5 的差异: 管道只拉日K范围或 15 天兜底窗口;
    这里 start_time=None 拉**全历史** —— 用于切换数据源后的因子修复、
    以及事件明细列扩表后的存量回填 (明细回填不改变 ex_factor,
    sync_adj_factor 的变化判定不会因此触发 enriched 重算)。

    下游联动与管道同语义: adj_factor 视图刷新 → 受影响个股 enriched
    局部重算(全部日期) → kline_enriched 视图刷新 → 两表缓存失效。
    enriched 尚未构建时跳过重算 (全量计算是盘后管道的职责)。
    """
    from datetime import datetime

    emit = on_progress or _noop
    adj_provider = _prefs.get_adj_factor_provider()
    if not (capset.has(Cap.ADJ_FACTOR) or adj_provider != "tickflow"):
        return {
            "adj_factor_symbols": 0,
            "adj_written": 0,
            "enriched_days": 0,
            "skipped_stages": ["sync_adj"],
            "reason": "无可用除权因子数据源",
        }

    emit("resolve_universe", 5, "解析标的池…")
    universe = _resolve_universe(capset, repo)
    emit("resolve_universe", 10, f"标的池规模:{len(universe)} 只")

    def _adj_chunk_progress(cur: int, tot: int) -> None:
        emit("sync_adj", 10 + int(55 * cur / tot),
             f"除权因子批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

    # 按需窗口: 钳到本地日K起点。前复权里早于任一根已存K线的事件在
    # cum/total 两侧同时出现、恰好抵消, 对所有已存价格零影响 (见
    # indicators.pipeline._apply_adj_factor) — 拉它们只会为远古事件
    # 逐只回补历史K线, 全市场一次曾多花 ~15 分钟。
    store_min = repo.earliest_daily_date()
    start = datetime(store_min.year, store_min.month, store_min.day) if store_min else None
    window_label = f"自 {store_min.isoformat()}" if store_min else "全历史"
    logger.info(
        "standalone adj sync: %d symbols, event window %s",
        len(universe), window_label,
    )
    emit("sync_adj", 10, f"获取除权因子 [{window_label}, {len(universe)} 只]…")
    written_adj, affected = kline_sync.sync_adj_factor(
        universe, repo, capset,
        start_time=start, end_time=datetime.now(),
        on_chunk_done=_adj_chunk_progress,
    )
    affected = sorted(set(affected))
    _refresh_single_view(repo, "adj_factor")
    emit("sync_adj", 65,
         f"除权因子完成,新增 {written_adj} 行,因子变更 {len(affected)} 只")
    _invalidate("adj_factor")

    # enriched 局部重算: 与管道「无新日期 + 有新除权因子」分支同语义 (只重算受影响个股)
    enriched_dir = repo.store.data_dir / "kline_daily_enriched"
    enriched_exists = enriched_dir.exists() and any(enriched_dir.glob("date=*"))
    written_enriched = 0
    if affected and enriched_exists:
        def _enriched_batch_progress(cur: int, tot: int) -> None:
            emit("compute_enriched", 65 + int(30 * cur / tot),
                 f"计算指标 批次 {cur}/{tot}", stage_pct=int(100 * cur / tot), skip_log=True)

        emit("compute_enriched", 65, f"增量计算 enriched ({len(affected)} 只个股)…")
        logger.info("compute_enriched: adj_factor incremental (standalone), %d symbols", len(affected))
        written_enriched = run_pipeline(symbols=affected, on_batch_done=_enriched_batch_progress)
        _refresh_single_view(repo, "kline_enriched")
        emit("compute_enriched", 95, f"enriched 完成,{len(affected)} 只个股")
        _invalidate("enriched")
    elif affected:
        logger.info("standalone adj sync: enriched 未构建, 跳过局部重算 (交由盘后管道全量计算)")

    emit("done", 100, "完成")
    return {
        "universe_size": len(universe),
        "adj_written": written_adj,
        "adj_factor_symbols": len(affected),
        "enriched_days": written_enriched,
        "skipped_stages": [],
    }


def warn_if_enriched_too_thin(data_dir: Path) -> int:
    """enriched 总覆盖天数; 低于常见指标暖机窗口时 WARN 引导全量回填 (#303)。

    返回天数供管道 result 上报。目录列举 O(天数), 不在热路径。
    """
    from app.services.screener import MIN_INDICATOR_WARMUP_DAYS, enriched_history_days

    days = enriched_history_days(data_dir)
    if days < MIN_INDICATOR_WARMUP_DAYS:
        logger.warning(
            "enriched 仅覆盖 %d 个交易日 (<%d): 指标暖机不足, 策略可能全部 0 命中且无提示 — "
            "建议全量回填 (同步标的维表 → 日K批量同步(带后缀符号) → 重算 enriched)",
            days, MIN_INDICATOR_WARMUP_DAYS,
        )
    return days


def _refresh_views(repo: KlineRepository) -> None:
    """刷新所有 DuckDB 视图 —— 委托给 repository 的唯一权威实现 rebuild_views()。"""
    repo.rebuild_views()


def _refresh_single_view(repo: KlineRepository, name: str) -> None:
    """刷新单个 DuckDB 视图。"""
    d = repo.store.data_dir
    paths = {
        "kline_daily": parquet_glob(d / "kline_daily"),
        "kline_enriched": parquet_glob(d / "kline_daily_enriched"),
        "kline_index_daily": parquet_glob(d / "kline_index_daily"),
        "kline_index_enriched": parquet_glob(d / "kline_index_enriched"),
        "kline_etf_daily": parquet_glob(d / "kline_etf_daily"),
        "kline_etf_enriched": parquet_glob(d / "kline_etf_enriched"),
        "kline_etf_minute": parquet_glob(d / "kline_etf_minute"),
        "kline_minute": parquet_glob(d / "kline_minute"),
        "adj_factor": parquet_glob(d / "adj_factor"),
        "adj_factor_etf": parquet_glob(d / "adj_factor_etf"),
        "instruments": parquet_glob(d / "instruments"),
        "instruments_index": parquet_glob(d / "instruments_index"),
        "instruments_etf": parquet_glob(d / "instruments_etf"),
    }
    path = paths.get(name)
    if not path:
        return
    repo.refresh_view(name, path)


def _resolve_minute_symbols(capset: CapabilitySet, repo=None) -> list[str]:
    """分钟 K 同步标的 — 与日K共用同一标的池。"""
    return _resolve_universe(capset, repo)


def _refresh_instruments_view(repo: KlineRepository) -> None:
    """单独刷新 instruments 视图。"""
    d = repo.store.data_dir
    repo.refresh_view("instruments", parquet_glob(d / "instruments"))


def _push_phase_change_alert(data_dir) -> None:
    """情绪周期阶段切换 → 推送监控通知(SSE toast + 监控中心)。

    阶段切换(如 退潮→冰点)是重要的市场信号, 原先只有打开市场环境页才能看到。
    复用 quote_service.push_alerts 广播通道; 未发生切换静默返回。
    """
    from app.services.market_phase import PHASE_LABELS
    from app.services.regime_builder import latest_phase_transition

    tr = latest_phase_transition(data_dir)
    if not tr:
        return
    prev, cur, d = tr
    msg = f"情绪周期阶段切换: {PHASE_LABELS.get(prev, prev)} → {PHASE_LABELS.get(cur, cur)} ({d})"
    severity = "warn" if cur in ("ebb", "ice") else "info"
    app_state = _get_app_state()
    qs = getattr(app_state, "quote_service", None) if app_state else None
    if qs:
        qs.push_alerts([{
            "source": "market",
            "type": "phase_change",
            "message": msg,
            "severity": severity,
        }])
    logger.info("phase change alert: %s (severity=%s)", msg, severity)


def _run_tracked(fn, job_label: str, **fn_kwargs) -> bool:
    """调度触发时包装 JobStore 跟踪，确保同步历史有记录。

    单飞: 若已有活跃(pending∨running)任务(手动同步中), 本次调度直接跳过, 不并发。
    重任务执行槽: 再挡一层僵尸并发(reap 后线程仍活时不得并行写 parquet)。
    返回 True 仅表示任务已成功并且执行槽已释放。

    `fn_kwargs` 只在非 None 时向下传: `_instruments_task` 这类任务只认
    `on_progress`, 多传一个 kwargs 就是 TypeError。补跑日与触发来源
    （`state_day` / `trigger`）就靠它透传给 `run_now`。

    这里**没有** `on_result` 钩子: 状态登记已下沉进 `run_now`（见其 docstring），
    留一个「跑完再回调写状态」的入口只会让下一处调用方再次漏记。
    """
    from app.services.pipeline_jobs import (
        JobCancelledError,
        job_store,
        release_run_slot,
        run_with_capacity,
        try_acquire_run_slot,
    )

    job_id, is_new = job_store.create()
    if not is_new:
        logger.info("scheduled %s 跳过: 已有活跃任务在运行 (job_id=%s)", job_label, job_id)
        return False
    if not try_acquire_run_slot(job_id):
        logger.warning("scheduled %s 跳过: 重任务执行槽被占用(疑似上次任务卡死)", job_label)
        job_store.fail(job_id, f"scheduled {job_label} skipped: 已有数据任务在运行")
        return False

    def progress(stage: str, pct: int, msg: str, stage_pct: int | None = None,
                 skip_log: bool = False) -> None:
        job_store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log)

    extra = {k: v for k, v in fn_kwargs.items() if v is not None}

    def _invoke():
        return fn(on_progress=progress, **extra) if extra else fn(on_progress=progress)

    succeeded = False
    try:
        result = run_with_capacity(job_id, _invoke)
        job_store.succeed(job_id, result)
        succeeded = True
        logger.info("scheduled %s completed: job_id=%s", job_label, job_id)
    except JobCancelledError:
        # 已由 terminate() 标记失败(卡死/手动取消), 拉取线程在分块回调处自行退出
        logger.warning("scheduled %s cancelled: job_id=%s", job_label, job_id)
    except Exception:
        logger.exception("scheduled %s failed: job_id=%s", job_label, job_id)
        job_store.fail(job_id, f"scheduled {job_label} failed")
    finally:
        release_run_slot(job_id)
    return succeeded


def _scheduled_pipeline_task(pipeline_fn, *, state_day=None, trigger="cron") -> None:
    """Run the scheduled lab cycle (weekly mining + daily guardian) after pipeline success.

    `state_day` / `trigger` 原样透传给 `pipeline_fn`（最终落到 `run_now`），
    由它自己登记 `pipeline_state`。None 的 kwargs 不会被传下去，所以
    `_instruments_task` 那种只认 `on_progress` 的任务不受影响。
    """
    ok = _run_tracked(
        pipeline_fn, "daily_pipeline", state_day=state_day, trigger=trigger,
    )
    if not ok:
        return
    try:
        from app.services.lab_schedule import run_scheduled_lab

        result = run_scheduled_lab(_get_app_state())
        logger.info("scheduled lab result: %s", result)
    except Exception:
        logger.exception(
            "scheduled lab enqueue failed; daily pipeline remains succeeded"
        )


def _record_state(repo_obj, trigger: str, result, state_day=None) -> None:
    """登记「当日数据到了没有」(见 services/pipeline_state.py)。

    用管道实际产出判定, 不列数据源清单, 新增数据源自动纳入。

    调用方已下沉到 `run_now` 自身（见其 docstring）: 这里保留独立函数只是为了让
    状态写盘失败可以被单独吞掉 —— 它绝不能阻断管道。
    """
    try:
        from app.market_time import cn_today
        from app.services.pipeline_state import record_attempt

        record_attempt(
            repo_obj.store.data_dir, state_day or cn_today(), result, trigger=trigger
        )
    except Exception as e:  # noqa: BLE001 — 状态记录失败不得阻断管道
        logger.warning("pipeline_state 记录失败: %s", e)


def _pipeline_with_state(
    scheduled_task, pipeline_fn, repo_obj, trigger: str, state_day=None
):
    """把「跑管道」包成 APScheduler 可调用的函数。

    状态登记已下沉到 `run_now`, 这里只负责「补跑哪一天」的位置参数适配:
    `_pipeline_retry` 补跑上一交易日时会传一个日期（位置参数），cron 任务由
    APScheduler 直接调用则不传 —— 所以 `_inner` 必须接受 0 或 1 个位置参数。
    2026-11-06 00:00~07:00 的 8 次补跑全部死在 `_inner()` 不收参数（TypeError），
    等于整晚没有兜底。
    """

    def _inner(day_override=None):
        # 复用 _scheduled_pipeline_task 的单飞/执行槽 + pipeline_fn 的 qs.paused()
        # 与 refresh_cache —— 不能自己直接调 run_now, 否则重试会与实时行情写同一批
        # parquet 造成竞态。
        #
        # 补跑日通过 `state_day` 传给 run_now（它自己登记状态），不再靠 on_result
        # 转发 —— on_result 只在调度路径存在，手动/修补路径没有，那正是
        # 2026-11-10 状态断更的成因。
        return scheduled_task(
            pipeline_fn,
            state_day=day_override or state_day,
            trigger=trigger,
        )

    return _inner


# ================================================================
# 定时复盘 (AI 大盘复盘报告)
# ================================================================

REVIEW_JOB_ID = "scheduled_review"


# 就绪门: 数据管道跑完之前不复盘, 否则复盘拿到的是昨天的数据。
# 2026-11-10 实测: 盘后管道 15:35 启动, 完整跑完最长 75 分钟, 而复盘原定 15:40
# 触发 —— 等于是"用前一天的数据写今天的复盘", 且报告里看不出这个事实。
REVIEW_POLL_INTERVAL = 300.0     # 每 5 分钟查一次 core_ready
REVIEW_READY_DEADLINE = dt_time(22, 0)   # 到这个点还没就绪就放弃(推 error, 不归档)


async def _wait_core_ready(data_dir: Path, day: date) -> bool:
    """轮询 `pipeline_state.core_ready` 直到就绪或到截止时刻。返回是否就绪。"""
    import asyncio
    from datetime import datetime

    from app.market_time import CN_TZ
    from app.services import pipeline_state

    if pipeline_state.core_ready(data_dir, day):
        return True
    deadline = datetime.combine(day, REVIEW_READY_DEADLINE, tzinfo=CN_TZ)
    while True:
        now = datetime.now(CN_TZ)
        if now >= deadline:
            logger.warning("scheduled review gave up waiting for core data at %s", now)
            return False
        sleep_for = min(REVIEW_POLL_INTERVAL, (deadline - now).total_seconds())
        if sleep_for <= 0:
            return False
        await asyncio.sleep(sleep_for)
        if pipeline_state.core_ready(data_dir, day):
            logger.info("scheduled review: core data ready at %s, starting", datetime.now(CN_TZ))
            return True


async def _run_scheduled_review(repo) -> None:
    """定时复盘 job: 等数据就绪 → 流式生成复盘 → 实时推 SSE → 落盘归档 → 推飞书。

    与手动「生成复盘」体验一致: 流式事件经 quote_service.push_review_event →
    /api/intraday/stream 的 review_progress 事件 → 前端 reviewStore, 用户开着复盘页
    即可看到报告边生成边显示, 切走再回来也能看到生成中/已生成。
    LLM 偶发断流(peer closed connection)时自动重试最多 2 次。
    任何异常都吞掉只记日志, 绝不影响调度器主循环。

    2026-11-23 起: 先等当日核心数据就绪(core_ready)再复盘, 非交易日直接跳过。
    定时时刻只决定"最早什么时候可以开始", 真正的开始时间是数据就绪时刻。
    """
    import json

    try:
        from app import secrets_store as ss
        from app.services import market_recap_reports

        # AI Key 未配置时跳过(避免每日报错刷日志)
        if not ss.get_ai_key():
            logger.info("scheduled review skipped: AI key not configured")
            return

        # 基准日只在入口取一次: 之后所有取数/归档都以它为锚, 跨零点也不会漂
        as_of = cn_today()
        try:
            from app.services import trading_calendar

            if not trading_calendar.is_trading_day(as_of):
                logger.info("scheduled review skipped: %s not a trading day", as_of)
                return
        except Exception as e:  # noqa: BLE001
            logger.warning("scheduled review: 交易日判定失败, 继续执行: %s", e)

        data_dir = repo.store.data_dir
        if not await _wait_core_ready(data_dir, as_of):
            msg = f"{as_of} 数据未在 {REVIEW_READY_DEADLINE:%H:%M} 前就绪, 今日复盘取消"
            logger.warning("scheduled review aborted: %s", msg)
            quote_service = getattr(_get_app_state(), "quote_service", None) or None
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "error", "message": msg}, ensure_ascii=False))
            return

        app_state = _get_app_state()
        quote_service = getattr(app_state, "quote_service", None) if app_state else None
        depth_service = getattr(app_state, "depth_service", None) if app_state else None

        # 调度侧同样要把 S10 快照递进服务层(服务层不得 import app.api)
        s10_snapshot = None
        try:
            from app.api.s10_premium import build_premium_snapshot

            s10_snapshot = build_premium_snapshot(quote_service)
        except Exception as e:  # noqa: BLE001
            logger.warning("scheduled review: S10 快照装配失败: %s", e)

        content, meta = await _stream_review_with_retry(
            repo, quote_service, depth_service, as_of=as_of, s10=s10_snapshot)
        if not content:
            logger.warning("scheduled review produced no content (meta=%s)", meta)
            # 通知前端进入 error 态(若有页面在听)
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "error", "message": "复盘生成失败,请稍后手动重试"},
                    ensure_ascii=False))
            return

        # 落盘: 与手动生成完全相同的归档格式
        mats = meta.get("materials") or {}
        market_recap_reports.save_report({
            "kind": "day",
            "as_of": meta.get("as_of") or as_of.isoformat(),
            "baseline_as_of": as_of.isoformat(),
            "focus": "",
            "content": content,
            "summary": meta.get("summary", ""),
            "emotion_score": meta.get("emotion_score"),
            "emotion_label": meta.get("emotion_label", ""),
            "data_dates": {
                "emotion": meta.get("emotion_data_date"),
                "sectors": (meta.get("emotion_data_date") or ""),
                "news": (mats.get("news_latest") if isinstance(mats, dict) else None),
                "holdings": (mats.get("holdings_date") if isinstance(mats, dict) else None),
                "s10": (mats.get("s10_nav_date") if isinstance(mats, dict) else None),
            },
            "sections": {"strategy": []},
        })
        logger.info("scheduled review saved: as_of=%s", meta.get("as_of"))

        # 通知前端: 生成完成且已归档(archived=true 让前端只刷新列表, 不重复归档)
        if quote_service:
            quote_service.push_review_event(json.dumps(
                {"type": "done", "archived": True}, ensure_ascii=False))

        # 推送门控: review_push_mode=manual 时定时复盘只归档不推送,
        # 由用户对当日报告显式确认后才推; auto 时保持既有自动推送行为。
        # 失败静默降级, 不影响已归档的报告。
        if _prefs.get_review_push_mode() == "auto":
            _maybe_push_review(content, meta)
    except Exception as e:  # noqa: BLE001
        logger.exception("scheduled review failed: %s", e)
        # 兜底: 异常时通知前端停止「生成中」状态, 避免页面卡在 streaming
        try:
            app_state = _get_app_state()
            qs = getattr(app_state, "quote_service", None) if app_state else None
            if qs:
                import json as _json
                qs.push_review_event(_json.dumps(
                    {"type": "error", "message": "复盘生成异常,请稍后手动重试"},
                    ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass


async def _stream_review_with_retry(repo, quote_service, depth_service,
                                    as_of: date | None = None,
                                    s10: dict | None = None) -> tuple[str, dict]:
    """流式生成复盘, 每个事件推 SSE + 累积内容。LLM 断流时最多重试 2 次。

    返回 (content, meta)。重试时推一个 retry 事件让前端清空已累积内容重新开始。
    成功(收到 done/无 error)或耗尽重试后返回。
    """
    import asyncio
    import json

    from app.services.market_recap import recap_market_stream

    max_attempts = 3  # 初次 + 2 次重试
    last_meta: dict = {}
    content_parts: list[str] = []

    for attempt in range(1, max_attempts + 1):
        content_parts = []  # 每次重试重新累积
        failed = False
        try:
            async for evt_json in recap_market_stream(repo, quote_service, depth_service,
                                                      as_of=as_of, s10=s10):
                evt = json.loads(evt_json)
                t = evt.get("type")

                # 推给前端(让开着页面的用户实时看到, 与手动一致)
                if quote_service:
                    quote_service.push_review_event(evt_json)

                if t == "meta":
                    last_meta = evt
                elif t == "delta" and evt.get("content"):
                    content_parts.append(evt["content"])
                elif t == "error":
                    failed = True
                    logger.warning("scheduled review stream error (attempt %d/%d): %s",
                                   attempt, max_attempts, evt.get("message"))
                    break  # 触发重试
                elif t == "done":
                    # 正常完成
                    return "".join(content_parts), last_meta
            # 流自然结束(无 done 事件)且有内容, 视为成功
            if content_parts and not failed:
                return "".join(content_parts), last_meta
        except Exception as e:  # noqa: BLE001
            # LLM 断流等异常(httpx.RemoteProtocolError)落到这里
            failed = True
            logger.warning("scheduled review stream exception (attempt %d/%d): %s",
                           attempt, max_attempts, e)

        # 失败: 决定是否重试
        if attempt < max_attempts:
            logger.info("scheduled review retrying in 3s (attempt %d → %d)", attempt, attempt + 1)
            # 通知前端: 即将重试, 清空已累积内容重新开始
            if quote_service:
                quote_service.push_review_event(json.dumps(
                    {"type": "retry", "attempt": attempt + 1}, ensure_ascii=False))
            await asyncio.sleep(3)

    # 耗尽重试, 返回已累积内容(可能为空)和最后 meta
    return "".join(content_parts), last_meta


def _maybe_push_review(content: str, meta: dict) -> None:
    """复盘报告归档后, 按 review_push_channels 选定的外部工具逐个推送完整报告。

    定时生成与手动生成共用本函数 (手动归档端点 POST /api/market-recap/reports 也会调用)。
    channels 为空则不推送; 复用监控中心的全局外部渠道配置。
    推送失败静默降级 (Webhook 是辅助通道), 不影响已归档的报告。
    """
    try:
        from app import secrets_store
        from app.services import email_adapter, preferences, webhook_adapter

        channels = preferences.get_review_push_channels()
        if not channels:
            return

        emotion = f"{meta.get('emotion_label') or ''}".strip()
        as_of = meta.get("as_of") or ""
        subtitle = as_of + (f" · 情绪 {emotion}" if emotion else "")

        for ch in channels:
            if ch == "feishu":
                url = preferences.get_feishu_webhook_url()
                if not url:
                    logger.info("review push(feishu) skipped: webhook not configured")
                    continue
                secret = preferences.get_feishu_webhook_secret()
                ok = webhook_adapter.send_feishu_card(
                    url, "每日复盘", subtitle, content, secret
                )
                logger.info("review push(feishu) %s", "sent" if ok else "failed")
            elif ch == "wecom":
                url = preferences.get_wecom_webhook_url()
                if not url:
                    logger.info("review push(wecom) skipped: webhook not configured")
                    continue
                # 企业微信 markdown 标题已含一级标题, subtitle 拼到正文首行
                full_body = (f"**{subtitle}**\n\n{content}" if subtitle else content)
                ok = webhook_adapter.send_wecom_markdown(
                    url, "每日复盘", full_body
                )
                logger.info("review push(wecom) %s", "sent" if ok else "failed")
            elif ch == "custom":
                url = preferences.get_custom_webhook_url()
                if not url:
                    logger.info("review push(custom) skipped: webhook not configured")
                    continue
                ok = webhook_adapter.send_custom(
                    url,
                    "每日复盘",
                    content,
                    "market_review",
                    meta,
                    secrets_store.get_custom_webhook_secret(),
                )
                logger.info("review push(custom) %s", "sent" if ok else "failed")
            elif ch == "email":
                config = preferences.get_email_smtp_config()
                if not email_adapter.is_configured(config):
                    logger.info("review push(email) skipped: SMTP not configured")
                    continue
                email_body = (f"{subtitle}\n\n{content}" if subtitle else content)
                ok = email_adapter.send_email(
                    config,
                    secrets_store.get_email_smtp_password(),
                    "每日复盘",
                    email_body,
                )
                logger.info("review push(email) %s", "sent" if ok else "failed")
            # 未来更多渠道在此追加分支
    except Exception as e:  # noqa: BLE001
        logger.warning("review push error: %s", e)


def _pipeline_retry_tick(data_dir, now, *, run, notify) -> str:
    """盘后补跑的一轮决策与执行; 返回动作字符串(便于测试断言)。

    补跑哪一天:
    - 今天已就绪 → 不跑;
    - 上一交易日未就绪, 或现在还没到收盘后(15:00 前) → 补上一交易日;
      凌晨时 cn_today() 已是新的一天, 那天根本没有收盘数据, 不能当目标
      (2026-11-04/05 实测空转整夜);
    - 否则补今天;
    - target 已就绪 → 不跑(凌晨补上一交易日的日子已就绪时避免整跑一遍)。

    熔断: 同一 target 连续 RETRY_MAX_CONSECUTIVE_FAILURES 轮未就绪 → 停手并
    告警一次(claim_escalation 记在状态文件, 重启也不重推)。熔断后不再每轮真跑,
    但按 RETRY_PROBE_COOLDOWN_HOURS 冷却窗口允许一次「探测性补跑」(不重发告警),
    上游晚到时无需人工触发即可恢复; 探测成功后 target 变 core_ready, 下一轮跳过。

    `run` 接收补跑日(今天的补跑传 None, 沿用既有 `_pipeline_with_state` 形态);
    `notify(target, msg)` 接收熔断日与告警文案。
    """
    from app.services import pipeline_state
    from app.services.trading_calendar import previous_trading_day

    day = now.date() if hasattr(now, "date") else now
    if pipeline_state.core_ready(data_dir, day):
        logger.info("pipeline retry: %s 核心数据已就绪, 跳过", day)
        return "skip_ready"

    target = day
    prev = previous_trading_day(day, data_dir)
    if prev is not None and (now.hour < 15 or not pipeline_state.core_ready(data_dir, prev)):
        target = prev
    if pipeline_state.core_ready(data_dir, target):
        logger.info("pipeline retry: %s 核心数据已就绪, 跳过", target)
        return "skip_ready"

    streak = pipeline_state.consecutive_failures(data_dir, target)
    if streak < pipeline_state.RETRY_MAX_CONSECUTIVE_FAILURES:
        logger.info("pipeline retry: %s 核心数据未就绪(连续 %d 轮), 补跑管道", target, streak)
        run(target if target != day else None)
        return "run"

    state = pipeline_state.load_state(data_dir, target) or {}
    if not state.get("retry_escalated_at"):
        if pipeline_state.claim_escalation(data_dir, target):
            msg = (
                f"⚠️ 管道连续 {streak} 轮未就绪, 已停止自动补跑: {target} "
                f"({'; '.join(pipeline_state.missing_summary(data_dir, target)) or '原因未记录'})"
            )
            logger.error(msg)
            notify(target, msg)
            return "escalate"
        logger.error(
            "pipeline retry: %s 连续 %d 轮未就绪, 已熔断(告警此前已发), 跳过",
            target, streak,
        )
        return "skip_escalated"

    if pipeline_state.mark_recovery_probe(data_dir, target, now):
        logger.warning(
            "pipeline retry: %s 已熔断(连续 %d 轮), 冷却窗口已过, 探测性补跑一轮",
            target, streak,
        )
        run(target if target != day else None)
        return "probe"
    logger.error(
        "pipeline retry: %s 连续 %d 轮未就绪, 已熔断(告警此前已发, 探测冷却中), 跳过",
        target, streak,
    )
    return "skip_escalated"


def _register_review_job(scheduler, repo, hour: int, minute: int) -> None:
    """注册/更新定时复盘 job(工作日 mon-fri, Asia/Shanghai)。

    供 start_scheduler(启动时) 和 settings API(改时间时) 共用。
    用 replace_existing=True, 重复注册只更新 trigger。

    注意: _run_scheduled_review 是协程函数, 必须把函数对象本身(配合 args)传给
    add_job, 而非用 lambda 包裹 —— 否则 APScheduler 会把 lambda 当同步函数在线程池
    执行, 仅得到一个未 await 的协程对象, 复盘实际不会运行。
    """
    scheduler.add_job(
        _run_scheduled_review,
        args=[repo],
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=hour, minute=minute,
                            timezone="Asia/Shanghai"),
        id=REVIEW_JOB_ID,
        # 复盘必须先等数据就绪, 不存在"迟到还能补"的场景; 2 小时的宽限只会让
        # 服务重启后凭空多跑一次昨天的复盘, 故收紧到 10 分钟。
        misfire_grace_time=600,
        replace_existing=True,
    )


def start_scheduler(repo: KlineRepository, capset: CapabilitySet) -> AsyncIOScheduler:
    """启动调度器。

    工作日 09:10 — 同步个股维表
    工作日 HH:MM — 盘后管道（时间由用户偏好决定，默认 15:35）
    """
    from app.services import preferences
    sched = preferences.get_pipeline_schedule()
    inst_sched = preferences.get_instruments_schedule()

    scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")

    # 盘前: 同步 instruments（时间由偏好决定）
    def _instruments_task(on_progress=None):
        emit = on_progress or _noop
        emit("sync_instruments", 0, "同步个股维表…")
        result = run_instruments_sync(repo)
        emit("done", 100, f"个股维表同步完成,{result.get('instruments_rows', 0)} 只标的")
        return result

    scheduler.add_job(
        lambda: _run_tracked(_instruments_task, "instruments_sync"),
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=inst_sched["hour"], minute=inst_sched["minute"],
                            timezone="Asia/Shanghai"),
        id="pre_market_instruments",
        misfire_grace_time=1800,
        replace_existing=True,
    )

    # 盘后: 日 K + enriched（时间由偏好决定）
    def _pipeline_then_refresh(
        on_progress=None, override_start_date=None, state_day=None, trigger="cron",
    ):
        # 与手动触发 (/api/pipeline/run) 对齐: 管道落盘后重建 Polars 内存缓存,
        # 否则 live_agg 的昨日连板数等基准列会停留在旧交易日, 次日开盘连板梯队
        # 整体少算一档 (仅手动触发或重启才会刷缓存, cron 调度路径此前漏了这步)。
        # 用 app.state 上的**实时** capset(周期重探会热更新它), 而非启动时捕获的
        # 旧 capset —— 否则 Key 中途过期/续费后, 调度管道仍按旧档位打端点。
        app_state = _get_app_state()
        capset_live = getattr(app_state, "capabilities", None) or capset
        # 管道运行期间暂停实时行情取数, 防止覆写同一批 parquet 竞态
        qs = getattr(app_state, "quote_service", None)
        try:
            if qs:
                with qs.paused():
                    result = run_now(repo, capset_live, on_progress=on_progress,
                                     override_start_date=override_start_date,
                                     trigger=trigger, state_day=state_day)
            else:
                result = run_now(repo, capset_live, on_progress=on_progress,
                                 override_start_date=override_start_date,
                                 trigger=trigger, state_day=state_day)
        finally:
            # 即便有阶段软失败(run_now 末尾抛 PipelineStageError), 已落盘的日K/enriched
            # 仍需刷进内存缓存, 否则 live_agg 基准列停留在旧交易日。放 finally 保证部分
            # 成功也生效; 随后异常继续上抛, 由 _run_tracked 标记任务 failed。
            repo.refresh_cache()
        return result

    scheduler.add_job(
        _pipeline_with_state(
            _scheduled_pipeline_task, _pipeline_then_refresh, repo, "cron"
        ),
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=sched["hour"], minute=sched["minute"],
                            timezone="Asia/Shanghai"),
        id="daily_pipeline",
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # ---- 盘后补跑: 上游当日数据没到就重试 ----
    # 2026-11-02 事故: 19:00 跑管道时 fuyao 收盘数据还没到(日K 0 天入库)、LGDB
    # 估值索引也没有该日, 管道照常往下走, 用盘中快照当收盘价把 regime 写坏
    # (涨停 51, 真值 126), 之后数据补全也没重算。这里每小时补一次, 直到核心
    # 数据就绪; 次日 08:00 仍未就绪则报警(列出缺哪些)。
    def _pipeline_retry():
        from app.market_time import cn_now

        def _run(day_override):
            _pipeline_with_state(
                _scheduled_pipeline_task, _pipeline_then_refresh, repo, "retry"
            )(day_override)

        def _notify(target, msg):
            try:
                from app.services.news_analysis import _push_wb

                _push_wb(f"管道熔断 {target}", msg[:600])
            except Exception as e:  # noqa: BLE001 — 报警失败不影响调度
                logger.warning("pipeline retry escalation push failed: %s", e)

        _pipeline_retry_tick(repo.store.data_dir, cn_now(), run=_run, notify=_notify)

    scheduler.add_job(
        _pipeline_retry,
        # 每小时一次, 只覆盖盘后到次日凌晨: 20:00~07:00。
        # 09:00 之后不再补跑 —— 那是盘中, 补跑会把盘中价格写进"当日收盘"分区。
        trigger=CronTrigger(day_of_week="mon-fri", hour="20-23,0-7", minute=0,
                            timezone="Asia/Shanghai"),
        id="daily_pipeline_retry",
        # 服务重启错过某次触发时, 1 小时内仍补跑; 超过就等下一个整点。
        misfire_grace_time=3600,
        # 多次错过只跑一次, 不排队补发。
        coalesce=True,
        # 上一次还没跑完就不叠加 —— 但 _run_tracked 的单飞会再挡一层。
        max_instances=1,
        replace_existing=True,
    )

    # 次日 08:00 数据缺口的最终告警(不重试, 只报告)。
    def _pipeline_ready_alert():
        from app.market_time import cn_today
        from app.services import pipeline_state
        from app.services.trading_day import is_trading_day

        # 周末 cn_today() 不是交易日 —— 直接跳过非交易日, 避免对没跑管道的日子报警。
        today = cn_today()
        if is_trading_day() is False:
            return

        # **报「最近一个未就绪的交易日」, 不是「今天」。** 2026-11-11 08:00 的
        # 真实情况是 11-10 的数据没到, 而 11-11 根本还没收盘 —— 旧文案报的是
        # 「2026-11-11 管道完全没有运行记录; ETF 日K 分区不存在」, 看告警的人会去
        # 查一个当天还没发生的事情, 根因(11-10)反而没被提到。
        data_dir = repo.store.data_dir
        day = pipeline_state.last_unready_trading_day(data_dir, today) or today
        missing = pipeline_state.missing_summary(data_dir, day)
        if not missing:
            logger.info("pipeline ready check: %s 无缺口", day)
            return
        streak = pipeline_state.consecutive_failures(data_dir, day)
        suffix = f" [连续 {streak} 轮未就绪]" if streak else ""
        msg = f"⚠️ {day} 数据未完整{suffix}: " + "; ".join(missing)
        logger.warning(msg)
        try:
            from app.services.news_analysis import _push_wb

            _push_wb(f"数据就绪检查 {day}", msg[:600])
        except Exception as e:  # noqa: BLE001 — 报警失败不影响主链路
            logger.warning("pipeline ready alert push failed: %s", e)

    scheduler.add_job(
        _pipeline_ready_alert,
        trigger=CronTrigger(day_of_week="mon-fri", hour=8, minute=0,
                            timezone="Asia/Shanghai"),
        id="daily_pipeline_ready_alert",
        misfire_grace_time=7200,
        replace_existing=True,
    )

    # 盘后: 五档盘口 sealed 定版(时间由偏好决定, 默认15:02, 范围15:01~18:00)
    depth_sched = preferences.get_depth_finalize_time()

    def _depth_finalize():
        depth_svc = getattr(_get_app_state(), "depth_service", None) if _get_app_state() else None
        if depth_svc:
            depth_svc.finalize()

    scheduler.add_job(
        _depth_finalize,
        trigger=CronTrigger(day_of_week="mon-fri",
                            hour=depth_sched["hour"], minute=depth_sched["minute"],
                            timezone="Asia/Shanghai"),
        id="depth_finalize",
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # live 分层生命周期: 热保留 5 个交易日, 之后归档 30 天, 再删除。
    # canonical 不受影响；失败只告警，不阻断盘后主链路。
    def _prune_live_partitions():
        from app.services.live_retention import run_retention

        try:
            result = run_retention(repo.store.data_dir, dry_run=False)
            if result["archived"] or result["deleted"]:
                logger.info(
                    "live retention: archived=%d deleted=%d skipped=%d cutoff=%s",
                    result["archived"], result["deleted"],
                    result["skipped"], result["hot_cutoff"],
                )
        except Exception as e:  # noqa: BLE001 — 清理失败不得影响行情/管道
            logger.warning("live retention failed (保留原数据): %s", e)

    scheduler.add_job(
        _prune_live_partitions,
        trigger=CronTrigger(hour=3, minute=30, timezone="Asia/Shanghai"),
        id="live_retention",
        misfire_grace_time=3600,
        replace_existing=True,
    )

    # 周期性能力重探: 付费 Key 中途过期/续费无需重启即可被发现。
    # 只热更新 app.state.capabilities(API 端点、盘后管道 _pipeline_then_refresh 均读它);
    # 档位变化记 WARNING, 让「Key 失效」在日志/前端可见, 不再静默按旧档位打 403 端点。
    def _reprobe_capabilities():
        from app.tickflow.policy import detect_capabilities, tier_label
        app_state = _get_app_state()
        if app_state is None:
            return
        try:
            old = getattr(app_state, "capabilities", None)
            old_n = len(old.all()) if old else -1
            new_capset = detect_capabilities(force=True)
            app_state.capabilities = new_capset
            new_n = len(new_capset.all())
            if old_n != new_n:
                logger.warning(
                    "能力集变化: %d → %d capabilities (档位=%s)。Key 过期/续费或端点波动, "
                    "已热更新 app.state.capabilities。", old_n, new_n, tier_label(),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("周期能力重探失败(保留现有能力集): %s", e)

    scheduler.add_job(
        _reprobe_capabilities,
        trigger=IntervalTrigger(minutes=60),
        id="reprobe_capabilities",
        misfire_grace_time=600,
        replace_existing=True,
    )

    # 分时缓冲定期落盘 (外挂③配套): 每 5 分钟把 intraday_buffer 合并进
    # kline_minute 当日分区 — 分钟策略盘中可读当日数据, 重启不丢当日分时。
    # 带 source="intraday_buffer" 口径标记; 官方盘后同步仍为最终口径。
    # 收盘后 15:35 管道前由 _persist_buffer_final(force=True) 落最终版。
    def _persist_buffer_tick():
        from app.services.intraday_persist import persist_buffer_snapshot
        app_state = _get_app_state()
        qs = getattr(app_state, "quote_service", None)
        if qs is None:
            return
        try:
            persist_buffer_snapshot(repo, qs)
        except Exception as e:  # noqa: BLE001 — 落盘失败不影响行情主链路
            logger.warning("分时缓冲落盘失败: %s", e)

    def _persist_buffer_final():
        from app.services.intraday_persist import persist_buffer_snapshot
        app_state = _get_app_state()
        qs = getattr(app_state, "quote_service", None)
        if qs is None:
            return
        try:
            persist_buffer_snapshot(repo, qs, force=True)
        except Exception as e:  # noqa: BLE001
            logger.warning("分时缓冲收盘落盘失败: %s", e)

    # 09:25 竞价快照: 集合竞价终态 → 全市场高开分布 + 竞价异动筛选。
    # 窗口极窄 (09:25~09:30), 且必须落在窗口内才有意义 —— 快照里的量比依赖
    # 「此刻的 volume 就是竞价成交量」, 一旦进了连续竞价, 累计量污染, 量比全错。
    # 因此设 3 个触发点 (09:26/09:28/09:29), 各自独立校验窗口, 先到的成功、
    # 后到的覆盖 (竞价后段分区仍在被 quote_service 覆写, 以最后一次为准)。
    # 服务层 check_capture_window 会拒绝窗口外调用, 所以多余触发点不会写坏数据。
    def _capture_auction_snapshot():
        from app.services.auction_snapshot import capture
        from app.services.trading_day import is_trading_day

        if is_trading_day() is False:
            return
        app_state = _get_app_state()
        repo = getattr(app_state, "repo", None)
        if repo is None:
            return
        industry_map: dict = {}
        try:
            from app.api.abnormal import _ext_label_maps

            industry_map, _ = _ext_label_maps(repo)
        except Exception as e:  # noqa: BLE001 — 归属只是展示增强
            logger.debug("竞价快照行业归属加载失败: %s", e)
        try:
            result = capture(repo.store.data_dir, industry_map=industry_map)
        except Exception as e:  # noqa: BLE001 — 竞价采集失败不影响行情主链路
            logger.warning("竞价快照采集失败: %s", e)
            return
        if result.get("state") != "ok":
            logger.info("竞价快照跳过: %s", result.get("reason"))

    for _minute in (26, 28, 29):
        scheduler.add_job(
            _capture_auction_snapshot,
            trigger=CronTrigger(day_of_week="mon-fri", hour=9, minute=_minute,
                                timezone="Asia/Shanghai"),
            id=f"auction_snapshot_{_minute:02d}",
            misfire_grace_time=60,
            replace_existing=True,
        )

    # WorkBuddy automation 搬迁 (2026-10-17): 交易采集/信号脚本族 → TSP scheduler
    from app.jobs.trading_scripts import register_trading_jobs
    register_trading_jobs(scheduler)

    # S10 溢价盘中推送 (二期B): 每 30 分钟检查跨阈值事件, 推 wb_tasks 看板
    def _s10_premium_push():
        from app.services.s10_push import push_premium_alerts
        try:
            r = push_premium_alerts()
            if r.get("pushed"):
                logger.info("S10 溢价推送: %s", r)
        except Exception as e:  # noqa: BLE001
            logger.warning("S10 溢价推送失败: %s", e)

    scheduler.add_job(
        _s10_premium_push,
        trigger=IntervalTrigger(minutes=30),
        id="s10_premium_push",
        misfire_grace_time=120,
        replace_existing=True,
    )

    scheduler.add_job(
        _persist_buffer_tick,
        trigger=IntervalTrigger(seconds=300),
        id="intraday_buffer_persist",
        misfire_grace_time=60,
        replace_existing=True,
    )
    # 收盘收尾: 15:31 一次 force 落盘 (15:00 后缓冲不再变化, 把全量定格进分区)
    scheduler.add_job(
        _persist_buffer_final,
        trigger=CronTrigger(day_of_week="mon-fri", hour=15, minute=31,
                            timezone="Asia/Shanghai"),
        id="intraday_buffer_persist_final",
        misfire_grace_time=600,
        replace_existing=True,
    )

    # 定时复盘 (AI 大盘复盘报告): 工作日到点自动生成并归档。
    # 默认关闭 —— 仅当用户在复盘页开启时才注册 job。
    # 复用 recap_market_once(非流式) + market_recap_reports.save_report(落盘)。
    # quote_service / depth_service 通过 _get_app_state() 延迟取用。
    review_sched = preferences.get_review_schedule()
    if review_sched["enabled"]:
        _register_review_job(scheduler, repo, review_sched["hour"], review_sched["minute"])
        logger.info("scheduled_review enabled @%02d:%02d mon-fri",
                    review_sched["hour"], review_sched["minute"])

    scheduler.start()
    logger.info("scheduler started; instruments@%02d:%02d, pipeline@%02d:%02d, depth@%02d:%02d mon-fri",
                inst_sched["hour"], inst_sched["minute"], sched["hour"], sched["minute"],
                depth_sched["hour"], depth_sched["minute"])
    return scheduler


# app_state 延迟引用(start_scheduler 在 lifespan 早期调用, app.state 可能还没就绪)
_app_state_ref = None


def set_app_state(app_state) -> None:
    """lifespan 注册 app.state 引用, 供 scheduled job 访问 depth_service 等单例。"""
    global _app_state_ref
    _app_state_ref = app_state


def _get_app_state():
    return _app_state_ref
