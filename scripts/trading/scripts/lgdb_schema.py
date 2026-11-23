#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 表结构约定 —— 仅保留「每日两融」（daily_margin）一张表。

2026-11-22 裁剪：本文件原定义 9 个迁移组 / 13 张物理表，服务于 ths/akshare 等
一整族 LGDB 采集脚本。清理 LGDB 数据源时，除两融外的表都已由 AxData 对应表
接管（情绪→market_mood、龙虎榜→dragon_tiger_stock/seat、净值→fund_nav、
板块→sector_member），那些采集脚本随之下线。

**两融是唯一没有 AxData 落盘表的项**，因此 `collect_margin.py` 保留，本文件为
其保留 daily_margin 定义。（2026-11-22 更正：AxData 缺的是「写入」不是「接口」
—— `eastmoney_margin_trading` 个股明细、`stock_margin_trading_tdx`、
`eastmoney_margin_market_tdx` 都在 catalog 里，只是没注册采集器。
若将来补上采集器，本文件连同 collect_margin.py、lgdb_client.py、
lgdb_writer.py 可一并删除。）

**注意口径**：本表是「LGDB 存量快照」，2026-11-05 之后已无新写入；两融是否
断供要看上游源，不能看本表（采集日报 2026-11-22 起改判东方财富
`RPTA_RZRQ_LSHJ`）。

key 约定：
- HTTP 新式路径为 `表:key[:key2]`，LGDB 实测最多两层 key。
- daily_margin 的主键只有 (date,)，因此 key 就是 `每日两融:<date>`。
"""
from dataclasses import dataclass, field
from typing import Dict, Tuple


@dataclass(frozen=True)
class LgdbTable:
    lgdb_name: str
    duckdb_table: str
    group: str
    key_fields: Tuple[str, ...]
    fields: Tuple[str, ...]
    field_types: Dict[str, str] = field(default_factory=dict)
    notes: str = ""


CUSTOM_TABLES: Tuple[LgdbTable, ...] = (
    LgdbTable(
        lgdb_name="每日两融",
        duckdb_table="daily_margin",
        group="两融日度",
        key_fields=("date",),
        fields=("date", "sh_balance", "sz_balance", "total_balance"),
        field_types={
            "date": "string",
            "sh_balance": "float",
            "sz_balance": "float",
            "total_balance": "float",
        },
        notes="远程 StockDB 日期为 VARCHAR，如 2026-07-02",
    ),
)
