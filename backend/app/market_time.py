"""Compatibility import for the extracted v1 market clock."""

import sys

from datetime import datetime, time as dt_time
from pathlib import Path

from tivelo_market_cn.legacy import market_time as _implementation

# backend/app/market_time.py -> repo/data
_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


# 本地覆盖：官方 in_continuous_session 只判工作日，不看交易日历。
# 官方 shim 用 sys.modules[__name__] 替换本模块，故先定义本地函数并挂到
# _implementation 上，替换后 `from app.market_time import ...` 仍拿到本地实现。
def _in_continuous_session(now: datetime | None = None) -> bool:
    """A股连续竞价时段 (北京时间): 9:30-11:30 / 13:00-15:00, 仅交易日。"""
    now = now or _implementation.cn_now()
    if now.weekday() >= 5:
        return False  # 周末零成本直判，不读盘
    from app.services import trading_calendar

    verdict = trading_calendar.is_trading_day(now.date(), _DATA_DIR)
    if verdict is False:
        return False  # 节假日：日历明确说休市
    return (
        dt_time(9, 30) <= now.time() <= dt_time(11, 30)
        or dt_time(13, 0) <= now.time() <= dt_time(15, 0)
    )


def _in_intraday_write_window(now: datetime | None = None) -> bool:
    """当日数据是否仍可能变化：集合竞价 9:15 到收盘后 5 分钟。

    窗口内当日行只能写 live；窗口外（收盘定版后）当日行可写 canonical。
    周末/节假日直接返回 False。
    """
    now = now or _implementation.cn_now()
    if now.weekday() >= 5:
        return False
    from app.services import trading_calendar

    verdict = trading_calendar.is_trading_day(now.date(), _DATA_DIR)
    if verdict is False:
        return False
    return dt_time(9, 15) <= now.time() < dt_time(15, 5)


_implementation.in_continuous_session = _in_continuous_session
_implementation.in_intraday_write_window = _in_intraday_write_window

sys.modules[__name__] = _implementation
