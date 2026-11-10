"""日K扩展字段回补接入 daily_pipeline —— 必须**不阻断**管道 (2026-10-23)。

用户定的口径: ext 回补进 daily_pipeline, 但**不作为看盘的强制条件**。
扩展字段 (pre_close/pct_chg/pe_ttm/pb/total_mv…) 缺了, 页面/实时行情/策略主链路
都照常工作 —— 读取端只在显式传 ext_columns 时才 JOIN 该表。

若把它计入 stage_errors, 整个管道会抛 PipelineStageError → job 终态 failed,
反过来让用户误以为"数据没同步成"而不敢用实时功能。故只 WARNING + 计数。
"""
from __future__ import annotations

import inspect

from app.jobs import daily_pipeline


def test_ext_backfill_does_not_append_stage_errors():
    """ext 回补的 except 分支不得 append 到 stage_errors。"""
    src = inspect.getsource(daily_pipeline.run_now)
    # 截取 ext 回补那一段 (从 Step 2.4 到 Step 2.5)
    start = src.index("Step 2.4")
    end = src.index("Step 2.5")
    block = src[start:end]

    assert "backfill_dates" in block, "应调用 backfill_dates"
    assert "stage_errors.append" not in block, (
        "ext 回补失败绝不能进 stage_errors —— 否则管道抛 PipelineStageError, "
        "job 终态 failed, 用户会误以为数据没同步成"
    )
    assert "logger.warning" in block, "失败至少要留 WARNING 日志"


def test_ext_backfill_result_keys_present():
    """run_now 的返回字典必须带 ext 回补的两个统计键。"""
    src = inspect.getsource(daily_pipeline.run_now)
    assert '"ext_backfill_rows"' in src
    assert '"ext_backfill_error"' in src


def test_axdata_ext_uses_store_data_dir():
    """`data_dir` 在 DataStore 上, 不在 KlineRepository 上。

    2026-11-10 实测踩到: 首版写成 `repo.data_dir`, 抛 AttributeError 后被下面的
    `except Exception` 吞成「日K扩展字段跳过」, 表面上管道成功、实际一行没写。
    这类静默失败只能靠源码断言拦住 —— 集成测试里 repo 是假对象, 照样会通过。
    """
    src = inspect.getsource(daily_pipeline.run_now)
    block = src[src.index("Step 2.4"): src.index("Step 2.5")]

    assert "repo.store.data_dir" in block, "AxData ext 写入必须用 repo.store.data_dir"
    assert "repo.data_dir" not in block, (
        "KlineRepository 没有 data_dir 属性; 写错会被 except 吞成静默跳过"
    )


def test_backfill_dates_is_callable_entry():
    """backfill_dates 必须存在且签名含 dates 参数 (供管道编程调用)。"""
    from app.services.lgdb_daily_ext_backfill import backfill_dates

    sig = inspect.signature(backfill_dates)
    assert "dates" in sig.parameters
    assert "day_workers" in sig.parameters
    assert "limit" in sig.parameters, "limit 用于冒烟, 管道虽不传但需保留"


def test_backfill_dates_handles_empty_dates():
    """空日期列表不应抛异常 (无交易日/周末场景)。"""
    from app.services.lgdb_daily_ext_backfill import backfill_dates

    r = backfill_dates([], log=lambda *a, **k: None)
    assert r["days"] == 0
    assert r["rows"] == 0
