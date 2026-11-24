"""盘后管道「当日数据就绪」判定 —— 防止 2026-11-02 那种「上游没数据照跑」复发。

事故复盘: 19:00 跑管道时 fuyao 收盘数据还没到 (`done, 0 days`)、LGDB 估值索引
也没有该日, 管道照常往下走, regime 用盘中快照当收盘价算出涨停 51 (真值 126),
之后数据补全也没有重算。这里锁定判定口径与状态记录行为。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.services import pipeline_state as ps

DAY = date(2026, 11, 2)
UNIVERSE = 5890


def _write_enriched(data_dir, day: date, rows: int, *, close_basis: bool = True) -> None:
    """写一个 enriched 分区。

    `close_basis=True` 模拟收盘定版 (quote_ts 全是 15:00:xx);
    `False` 模拟盘中/回补写入 (quote_ts 全空) —— 2026-11-03 19:00 那次就是这个形态。
    """
    part = data_dir / "kline_daily_enriched" / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    ts = None
    if close_basis:
        from datetime import datetime as _dt, timezone as _tz

        ts = int(_dt(day.year, day.month, day.day, 7, 0, 30, tzinfo=_tz.utc).timestamp() * 1000)
    pl.DataFrame(
        {
            "symbol": [f"{i:06d}.SZ" for i in range(rows)],
            "quote_ts": [ts] * rows,
        }
    ).write_parquet(part / "part.parquet")


def _result(**over) -> dict:
    base = {
        "universe_size": UNIVERSE,
        "daily_days": 1,
        "enriched_days": 1,
        "ext_backfill_rows": 5600,
        "ext_backfill_error": None,
        "minute_rows": 4,
        "stage_errors": [],
    }
    base.update(over)
    return base


def test_core_ready_when_daily_and_enriched_complete(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is True
    assert ready["ext_ready"] is True
    assert ready["missing"] == []


def test_quote_ts_absent_does_not_block(tmp_path):
    """2026-11-03 的真实形态: 分区行数够 (5569/5890), 但 quote_ts 全空。

    quote_ts 只反映「哪条代码路径写的」—— `sync_and_persist_daily_batch`
    (走 fuyao 历史接口)不填, `quote_service` 才填。当天收盘价与 fuyao
    逐只比对完全一致, 数据是对的, 不能因此判未就绪。
    """
    _write_enriched(tmp_path, DAY, 5570, close_basis=False)
    ready = ps.compute_readiness(_result(daily_days=0), tmp_path, DAY)
    assert ready["core_ready"] is True
    # 诊断字段仍然如实记录
    assert ready["close_basis"] == 0.0


def test_daily_days_zero_alone_does_not_block(tmp_path):
    """`daily_days` 恒为 0 是管道的既有语义, 不能拿它当「数据没到」的判据。"""
    _write_enriched(tmp_path, DAY, 5570, close_basis=True)
    ready = ps.compute_readiness(_result(daily_days=0), tmp_path, DAY)
    assert ready["core_ready"] is True


def test_not_ready_when_enriched_is_only_a_fragment(tmp_path):
    """11-02 19:01 那次 enriched 只重算了 3 只有除权的标的。

    `enriched_days=1` 看着像成功, 实际覆盖 3/5890。必须按行数比例判, 不能只看
    enriched_days。
    """
    _write_enriched(tmp_path, DAY, 3, close_basis=True)
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is False
    assert any("行" in m for m in ready["missing"])
    assert ready["coverage"] < ps.ENRICHED_COVERAGE_MIN


def test_missing_enriched_partition_entirely(tmp_path):
    ready = ps.compute_readiness(_result(), tmp_path, DAY)
    assert ready["core_ready"] is False
    assert ready["enriched_rows"] == 0


def test_ext_zero_rows_is_reported_but_does_not_block_core(tmp_path):
    """扩展字段缺了只记缺失, 不把 core_ready 打成 False (2026-10-23 既定口径)。"""
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(_result(ext_backfill_rows=0), tmp_path, DAY)
    assert ready["core_ready"] is True
    assert ready["ext_ready"] is False
    assert any("估值 ext" in m for m in ready["missing"])


def test_ext_error_is_surfaced_in_missing(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ready = ps.compute_readiness(
        _result(ext_backfill_rows=0, ext_backfill_error="索引中无该日期键"),
        tmp_path,
        DAY,
    )
    assert any("取数出错" in m for m in ready["missing"])


def test_ext_missing_not_reported_when_core_also_missing(tmp_path):
    """核心都没到时, 不再罗列增强层缺失 —— 免得淹没真正的原因。"""
    _write_enriched(tmp_path, DAY, 0)
    ready = ps.compute_readiness(_result(daily_days=0, ext_backfill_rows=0), tmp_path, DAY)
    assert not any("估值 ext" in m for m in ready["missing"])


def test_record_attempt_appends_history(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    _write_enriched(tmp_path, DAY, 3)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert len(state["attempts"]) == 2
    assert [a["trigger"] for a in state["attempts"]] == ["cron", "retry"]
    assert state["attempts"][0]["core_ready"] is True
    assert state["attempts"][1]["core_ready"] is False
    assert state["core_ready"] is False


def test_record_attempt_records_upstream_snapshot(tmp_path):
    """downstream(regime) 据此判断「上游后来补齐了 → 该重算」。"""
    _write_enriched(tmp_path, DAY, 3)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert state["upstream"]["enriched_rows"] == 3

    # 上游补齐后, 快照必须变化, 以便判定「该重算」
    _write_enriched(tmp_path, DAY, 5570)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert state["upstream"]["enriched_rows"] == 5570


def test_core_ready_false_without_state_file(tmp_path):
    """19:00 那次根本没跑成(服务重启/崩溃) 时, 重试必须兜底 → 返回 False。"""
    assert ps.core_ready(tmp_path, DAY) is False


def test_core_ready_reads_written_state(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert ps.core_ready(tmp_path, DAY) is True


def test_missing_summary_without_state(tmp_path):
    missing = ps.missing_summary(tmp_path, DAY)
    assert len(missing) == 2
    assert "完全没有运行记录" in missing[0]
    # 管道没跑 → ETF 分区自然也没有, 两条缺口都要报
    assert "ETF 日K" in missing[1]


def test_missing_summary_reports_gaps(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(ext_backfill_rows=0), trigger="cron")
    missing = ps.missing_summary(tmp_path, DAY)
    assert any("估值 ext" in m for m in missing)


def test_corrupt_state_file_does_not_raise(tmp_path):
    path = tmp_path / ps.STATE_DIR / f"{DAY.isoformat()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert ps.load_state(tmp_path, DAY) is None
    assert ps.core_ready(tmp_path, DAY) is False

    # 损坏后仍能重建并写入
    _write_enriched(tmp_path, DAY, 5570)
    state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert state["core_ready"] is True


def test_attempts_capped(tmp_path):
    _write_enriched(tmp_path, DAY, 5570)
    for _ in range(25):
        state = ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert len(state["attempts"]) == 20


@pytest.mark.parametrize("rows,expected", [(5570, True), (5350, True), (5200, False)])
def test_coverage_threshold(tmp_path, rows, expected):
    _write_enriched(tmp_path, DAY, rows)
    assert ps.compute_readiness(_result(), tmp_path, DAY)["core_ready"] is expected


# ---- ETF 品种覆盖检查 (2026-11-04 事故: ETF 分区丢 87 只 REIT/LOF 却一直「就绪」) ----

def _write_etf(data_dir, day: date, n: int, *, with_source: bool = True) -> None:
    part = data_dir / "kline_etf_daily" / f"date={day.isoformat()}"
    part.mkdir(parents=True, exist_ok=True)
    data = {"symbol": [f"{510000 + i:06d}.SH" for i in range(n)], "date": [day] * n}
    if with_source:
        data["source"] = ["gtimg_agg"] * n
    pl.DataFrame(data).write_parquet(part / "part.parquet")


def test_etf_coverage_missing_partition(tmp_path):
    cov = ps.etf_coverage(tmp_path, DAY)
    assert cov["available"] is False
    assert cov["ok"] is False


def test_etf_coverage_ok_when_no_loss(tmp_path):
    _write_etf(tmp_path, date(2026, 10, 31), 2176)
    _write_etf(tmp_path, DAY, 2176)
    cov = ps.etf_coverage(tmp_path, DAY)
    assert cov["available"] is True
    assert cov["lost"] == 0
    assert cov["ok"] is True


def test_etf_coverage_flags_symbol_loss(tmp_path):
    """11-04 复刻: 2176 → 2109, 丢 87 只。"""
    prev = date(2026, 10, 31)
    _write_etf(tmp_path, prev, 2176)
    _write_etf(tmp_path, DAY, 2109)
    cov = ps.etf_coverage(tmp_path, DAY)
    assert cov["prev_rows"] == 2176
    assert cov["rows"] == 2109
    assert cov["lost"] == 67  # 2109 只全部来自 prev 的前 2109 只
    assert cov["ok"] is False


def test_etf_coverage_tolerates_small_loss_in_large_universe(tmp_path):
    """大盘子 1% 容差与自检一致: 2176 只里少 4 只(停牌)不应报未就绪。"""
    prev = date(2026, 10, 31)
    _write_etf(tmp_path, prev, 2176)
    _write_etf(tmp_path, DAY, 2172)
    cov = ps.etf_coverage(tmp_path, DAY)
    assert cov["lost"] == 4
    assert cov["ok"] is True


def test_missing_summary_reports_etf_gap(tmp_path):
    _write_etf(tmp_path, date(2026, 10, 31), 2176)
    _write_etf(tmp_path, DAY, 2109)
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    missing = ps.missing_summary(tmp_path, DAY)
    assert any("ETF 日K" in m and "少" in m for m in missing)


def test_missing_summary_ok_when_etf_complete(tmp_path):
    prev = date(2026, 10, 31)
    _write_etf(tmp_path, prev, 2176)
    _write_etf(tmp_path, DAY, 2176)
    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert ps.missing_summary(tmp_path, DAY) == []


# ---- 熔断与告警口径 (0-2) ------------------------------------------------
# 2026-11-10 那一夜: 20:00~07:00 每小时一轮, 共 10 轮失败, 每轮都真跑完整条
# 管道(75 分钟), 没有任何机制在连续失败后停手, 也没有告警升级。

def test_consecutive_failures_counts_only_trailing_streak(tmp_path):
    """中间成功过一次就清零 —— 「19:00 没就绪 → 20:00 补跑成功」不算 2 次失败。"""
    _write_enriched(tmp_path, DAY, 0)  # 空分区 → 未就绪
    ps.record_attempt(tmp_path, DAY, _result(), trigger="cron")
    assert ps.consecutive_failures(tmp_path, DAY) == 1

    _write_enriched(tmp_path, DAY, 5570)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert ps.consecutive_failures(tmp_path, DAY) == 0


def test_consecutive_failures_reaches_breaker_threshold(tmp_path):
    _write_enriched(tmp_path, DAY, 0)
    for _ in range(ps.RETRY_MAX_CONSECUTIVE_FAILURES):
        ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert ps.consecutive_failures(tmp_path, DAY) == ps.RETRY_MAX_CONSECUTIVE_FAILURES


def test_consecutive_failures_without_state_is_zero(tmp_path):
    """从没跑过 ≠ 连续失败。没状态时该由重试去跑一次, 不该直接熔断。"""
    assert ps.consecutive_failures(tmp_path, DAY) == 0


def test_claim_escalation_only_once(tmp_path):
    """每小时都会撞到熔断, 但告警只能推一次; 标记落在状态文件里, 重启也不重推。"""
    _write_enriched(tmp_path, DAY, 0)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert ps.claim_escalation(tmp_path, DAY) is True
    assert ps.claim_escalation(tmp_path, DAY) is False
    # 标记不污染 attempts
    assert len(ps.load_state(tmp_path, DAY)["attempts"]) == 1


def _write_calendar(data_dir, days: list[date]) -> None:
    path = data_dir / "trading_calendar" / "all.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {
            "date": days,
            "is_open": [True] * len(days),
            "source": ["test"] * len(days),
            "updated_at": [None] * len(days),
        }
    ).write_parquet(path)


def test_last_unready_trading_day_reports_yesterday_not_today(tmp_path):
    """08:00 该报 11-10 未就绪, 不该报「11-11 完全没有运行记录」。

    2026-11-11 08:00 的真实告警是「2026-11-11 管道完全没有运行记录;
    ETF 日K (2026-11-11 分区不存在)」—— 而 11-11 当天 19:00 才该跑,
    08:00 当然没有记录。告警把「昨天的失败」报成了「今天的缺席」。
    """
    from app.services import trading_calendar

    yesterday, today = date(2026, 11, 10), date(2026, 11, 11)
    _write_calendar(tmp_path, [date(2026, 11, 6), yesterday, today])
    trading_calendar.load(tmp_path, force=True)

    _write_enriched(tmp_path, yesterday, 0)  # 11-10 未就绪
    ps.record_attempt(tmp_path, yesterday, _result(), trigger="retry")

    assert ps.last_unready_trading_day(tmp_path, today) == yesterday


def test_last_unready_trading_day_none_when_all_ready(tmp_path):
    from app.services import trading_calendar

    yesterday, today = date(2026, 11, 10), date(2026, 11, 11)
    _write_calendar(tmp_path, [yesterday, today])
    trading_calendar.load(tmp_path, force=True)

    _write_enriched(tmp_path, yesterday, 5570)
    ps.record_attempt(tmp_path, yesterday, _result(), trigger="cron")

    assert ps.last_unready_trading_day(tmp_path, today) is None


def test_last_unready_trading_day_skips_non_trading_days(tmp_path):
    """周末不该被当成「未就绪的交易日」报出来。"""
    from app.services import trading_calendar

    friday, saturday, sunday = date(2026, 11, 6), date(2026, 11, 7), date(2026, 11, 8)
    _write_calendar(tmp_path, [friday])
    trading_calendar.load(tmp_path, force=True)

    _write_enriched(tmp_path, friday, 5570)
    ps.record_attempt(tmp_path, friday, _result(), trigger="cron")

    assert ps.last_unready_trading_day(tmp_path, sunday) is None


def test_enriched_rows_counts_stream_only_partition(tmp_path):
    """分区首写落在 `part-stream-{i}.parquet` 时, 就绪判定必须仍然看到数据。

    2026-11-10 那一夜的直接机制: 23:23 那轮把 11-10 的数据写成了
    `part-stream-0.parquet`, 而 `enriched_rows_for` 只读 `part.parquet`,
    读到 0 行 → core_ready=False → 凌晨 8 轮重试全部判「未就绪」并真跑了一遍
    完整管道(每轮 75 分钟)。数据一直在盘上, 只是名字不对。
    """
    day_dir = tmp_path / "kline_daily_enriched" / f"date={DAY.isoformat()}"
    day_dir.mkdir(parents=True)
    pl.DataFrame(
        {"symbol": [f"{i:06d}.SZ" for i in range(5570)], "quote_ts": [None] * 5570}
    ).write_parquet(day_dir / "part-stream-0.parquet")

    assert ps.enriched_rows_for(tmp_path, DAY) == 5570
    assert ps.compute_readiness(_result(), tmp_path, DAY)["core_ready"] is True
    assert ps.close_basis_ratio(tmp_path, DAY) == 0.0


def test_enriched_rows_ignores_empty_directory(tmp_path):
    (tmp_path / "kline_daily_enriched" / f"date={DAY.isoformat()}").mkdir(parents=True)
    assert ps.enriched_rows_for(tmp_path, DAY) == 0
    assert ps.close_basis_ratio(tmp_path, DAY) is None


# ───────────────────────── 熔断后的恢复探测冷却 ─────────────────────────


def test_mark_recovery_probe_cooldown(tmp_path):
    """4 小时冷却窗口内只允许一次探测, 且不碰 attempts / core_ready / 熔断标记。"""
    from datetime import datetime

    _write_enriched(tmp_path, DAY, 0)
    ps.record_attempt(tmp_path, DAY, _result(), trigger="retry")
    assert ps.claim_escalation(tmp_path, DAY) is True
    before = ps.load_state(tmp_path, DAY)

    t0 = datetime(2026, 11, 24, 0, 30)
    assert ps.mark_recovery_probe(tmp_path, DAY, t0) is True
    state = ps.load_state(tmp_path, DAY)
    assert state["recovery_probe_at"] == "2026-11-24 00:30:00"
    # 冷却内: 拒绝并保持原值
    assert ps.mark_recovery_probe(tmp_path, DAY, datetime(2026, 11, 24, 4, 29)) is False
    # 满 4 小时: 允许并覆盖
    assert ps.mark_recovery_probe(tmp_path, DAY, datetime(2026, 11, 24, 4, 31)) is True
    assert ps.load_state(tmp_path, DAY)["recovery_probe_at"] == "2026-11-24 04:31:00"

    after = ps.load_state(tmp_path, DAY)
    assert after["attempts"] == before["attempts"]
    assert after["core_ready"] == before["core_ready"]
    assert after["retry_escalated_at"] == before["retry_escalated_at"]


def test_mark_recovery_probe_tolerates_corrupt_timestamp(tmp_path):
    """recovery_probe_at 不可解析时按「从未探测」处理, 不抛异常。"""
    from datetime import datetime

    path = tmp_path / ps.STATE_DIR / f"{DAY.isoformat()}.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"recovery_probe_at": "not-a-time"}', encoding="utf-8")
    assert ps.mark_recovery_probe(tmp_path, DAY, datetime(2026, 11, 24, 1, 0)) is True


def test_mark_recovery_probe_treats_future_timestamp_as_expired(tmp_path):
    """recovery_probe_at 落在未来(时钟回拨/NTP/手改)时必须允许探测, 不能永久卡死。

    朴素写法 `now - last < cooldown` 在未来时间戳下差值恒为负 → 永远判「冷却中」
    → 探测被永久跳过 → 熔断恢复静默失效(正是本次要消灭的那类问题)。
    未来时间戳不可能由本函数正常写入, 故按「记录无效、允许探测」处理。
    """
    from datetime import datetime

    path = tmp_path / ps.STATE_DIR / f"{DAY.isoformat()}.json"
    path.parent.mkdir(parents=True)
    # 探测记录比 now 晚 34 小时
    path.write_text(
        '{"recovery_probe_at": "2026-11-25 12:00:00"}', encoding="utf-8")

    now = datetime(2026, 11, 24, 2, 0)
    assert ps.mark_recovery_probe(tmp_path, DAY, now) is True
    # 且必须把错误值覆盖成正确值, 否则后续仍会卡住
    assert ps.load_state(tmp_path, DAY)["recovery_probe_at"] == "2026-11-24 02:00:00"
    # 覆盖后冷却语义恢复正常: 冷却内拒绝
    assert ps.mark_recovery_probe(tmp_path, DAY, datetime(2026, 11, 24, 5, 0)) is False
    # 满 4 小时允许
    assert ps.mark_recovery_probe(tmp_path, DAY, datetime(2026, 11, 24, 6, 1)) is True
