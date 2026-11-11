"""ETF 日K本轮取数起点 —— 防止每晚从 2004 年全量重拉。

事故形态(2026-11-11 实测): 19:00 那轮总共 69 分钟, 其中 **57m46s(83%)** 是 ETF
日K回填 —— 182 个取数窗口、2,492,576 行, 单批 20-24 秒; 5,457 个 ETF 分区的
mtime 每晚被刷一遍(同时 kline_daily 只有 1~2 个分区在动)。

根因是起点算成了 `min(earliest_point, today-365)`, 而 earliest_point 是库里最早
的分区(2004-03-22) —— 于是起点**恒等于 2004**, 「覆盖不足 1 年则回补」这条判断
永远走不到它想走的那一支。
"""

from __future__ import annotations

from datetime import date, timedelta

from app.jobs.daily_pipeline import _etf_daily_sync_start

TODAY = date(2026, 11, 11)


def _dates(start: date, end: date) -> list[str]:
    out, cur = [], start
    while cur <= end:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def test_history_is_enough_resumes_from_last_partition():
    """历史已有 22 年 → 起点是最后一个已有分区, 不是 2004。"""
    enriched = _dates(date(2026, 10, 1), date(2026, 11, 10))
    daily = _dates(date(2004, 3, 22), date(2026, 11, 10))

    start = _etf_daily_sync_start(TODAY, enriched, daily)

    assert start == date(2026, 11, 10)
    # 与末日重叠一天是幂等的(append 是 merge 语义), 这里断言「不回 2004」
    assert start > TODAY - timedelta(days=365)


def test_resume_uses_earlier_of_the_two_last_dates():
    """enriched 落后 raw daily 时, 起点取更靠前的那个末日, 把中间段补上。"""
    enriched = _dates(date(2026, 10, 1), date(2026, 11, 6))
    daily = _dates(date(2004, 3, 22), date(2026, 11, 10))

    start = _etf_daily_sync_start(TODAY, enriched, daily)

    assert start == date(2026, 11, 6)


def test_short_history_backfills_to_one_year():
    """新装/换库, 历史不足 1 年 → 回补到 1 年前, 不是 3 年也不是 2004。"""
    enriched = _dates(date(2026, 10, 1), date(2026, 11, 10))
    daily = _dates(date(2026, 10, 1), date(2026, 11, 10))

    start = _etf_daily_sync_start(TODAY, enriched, daily)

    assert start == TODAY - timedelta(days=365)


def test_first_run_without_enriched_backfills_three_years():
    """完全空库才走 3 年回补 (二开保留, 上游为 1 年)。"""
    assert _etf_daily_sync_start(TODAY, [], []) == TODAY - timedelta(days=365 * 3)


def test_missing_raw_daily_does_not_force_full_backfill():
    """enriched 历史够 1 年、raw daily 目录缺失(被清理过)时, 不能退回 2004/3 年。"""
    enriched = _dates(date(2024, 1, 2), date(2026, 11, 10))

    start = _etf_daily_sync_start(TODAY, enriched, [])

    assert start == date(2026, 11, 10)


def test_missing_raw_daily_with_short_enriched_backfills_one_year():
    """只有几十天 enriched 时「历史不足」的判定是对的: 补到 1 年前, 不是 2004。"""
    enriched = _dates(date(2026, 10, 1), date(2026, 11, 10))

    start = _etf_daily_sync_start(TODAY, enriched, [])

    assert start == TODAY - timedelta(days=365)
