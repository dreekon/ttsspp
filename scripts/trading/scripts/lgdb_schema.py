#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 待迁移自定义表结构约定。

对应 docs/数据源迁移-lgdb-20260825.md 的 9 个迁移组。
其中“同花顺采集”组包含 3 张物理表，因此本文件提供 9 个组 / 11 张物理表定义。

key 约定：
- HTTP 新式路径为 `表:key[:key2]`，LGDB 实测最多两层 key。
- 原 DuckDB 主键超过两列的，把剩余主键字段压缩进第二层 key，
  例如 daily_lhb 的 (date, code, reason) -> 每日龙虎榜:(date, "code:reason")。
- user_account_ledger 原表无业务主键，且现有 14 个值列组合无重复；
  迁移时按原 rowid 顺序生成 seq，key 为 (date, seq)，保证幂等覆盖并保留顺序。
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple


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
        lgdb_name="每日板块",
        duckdb_table="daily_sectors",
        group="行业板块行情",
        key_fields=("date", "sector_code"),
        fields=(
            "date",
            "sector_code",
            "sector_name",
            "change_pct",
            "amount",
            "source",
        ),
        field_types={
            "date": "string",
            "sector_code": "string",
            "sector_name": "string",
            "change_pct": "float",
            "amount": "float",
            "source": "string",
        },
        notes="远程 StockDB 实测定为 VARCHAR，date 形如 2024-01-03；amount 单位亿元",
    ),
    LgdbTable(
        lgdb_name="每日概念",
        duckdb_table="daily_concepts",
        group="概念板块行情",
        key_fields=("date", "concept_code"),
        fields=(
            "date",
            "concept_code",
            "concept_name",
            "change_pct",
            "amount",
            "source",
        ),
        field_types={
            "date": "string",
            "concept_code": "string",
            "concept_name": "string",
            "change_pct": "float",
            "amount": "float",
            "source": "string",
        },
        notes="远程 StockDB 实测定为 VARCHAR；amount 单位亿元",
    ),
    LgdbTable(
        lgdb_name="每日大盘",
        duckdb_table="daily_market",
        group="大盘行情",
        key_fields=("date", "index_code"),
        fields=(
            "date",
            "index_code",
            "close",
            "change_pct",
            "volume",
            "amount",
            "source",
        ),
        field_types={
            "date": "string",
            "index_code": "string",
            "close": "float",
            "change_pct": "float",
            "volume": "float",
            "amount": "float",
            "source": "string",
        },
        notes="volume 单位股，amount 单位元；每日 3 行指数",
    ),
    LgdbTable(
        lgdb_name="每日情绪",
        duckdb_table="daily_sentiment",
        group="市场情绪",
        key_fields=("date",),
        fields=(
            "date",
            "limit_up_count",
            "limit_down_count",
            "broken_up_count",
            "strong_count",
            "up_ratio",
            "activity_score",
        ),
        field_types={
            "date": "string",
            "limit_up_count": "int",
            "limit_down_count": "int",
            "broken_up_count": "int",
            "strong_count": "int",
            "up_ratio": "string",
            "activity_score": "string",
        },
        notes="远程 StockDB 日期实为 8 位字符串，如 20260826",
    ),
    LgdbTable(
        lgdb_name="每日龙虎榜",
        duckdb_table="daily_lhb",
        group="龙虎榜",
        key_fields=("date", "code:reason"),
        fields=(
            "date",
            "code",
            "name",
            "reason",
            "close",
            "chg_pct",
            "net_buy",
        ),
        field_types={
            "date": "string",
            "code": "string",
            "name": "string",
            "reason": "string",
            "close": "float",
            "chg_pct": "float",
            "net_buy": "float",
        },
        notes="原 PK 三列 (date, code, reason) 压缩为两层 key (date, code:reason)",
    ),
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
    LgdbTable(
        lgdb_name="基金净值",
        duckdb_table="etf_nav",
        group="ETF 净值",
        key_fields=("code", "date"),
        fields=(
            "code",
            "date",
            "nav",
            "acc_nav",
            "source",
            "created_at",
        ),
        field_types={
            "code": "string",
            "date": "string",
            "nav": "float",
            "acc_nav": "float",
            "source": "string",
            "created_at": "string",
        },
        notes="与 DuckDB 主键 (code, date) 一致",
    ),
    LgdbTable(
        lgdb_name="资金流水",
        duckdb_table="user_account_ledger",
        group="资金流水",
        key_fields=("date", "seq"),
        fields=(
            "date",
            "trade_date",
            "code",
            "name",
            "action",
            "qty",
            "price",
            "amount",
            "fee",
            "cash_balance",
            "position_balance",
            "market",
            "source",
            "updated_at",
            "seq",
        ),
        field_types={
            "date": "bigint",
            "trade_date": "bigint",
            "code": "string",
            "name": "string",
            "action": "string",
            "qty": "float",
            "price": "float",
            "amount": "float",
            "fee": "float",
            "cash_balance": "float",
            "position_balance": "bigint",
            "market": "string",
            "source": "string",
            "updated_at": "string",
            "seq": "bigint",
        },
        notes="无业务主键；seq 由原 rowid 顺序生成，key=(date, seq)",
    ),
    LgdbTable(
        lgdb_name="同花顺竞价异动",
        duckdb_table="ths_auction_anomaly",
        group="同花顺采集",
        key_fields=("date", "market:ts:code"),
        fields=(
            "date",
            "market",
            "ts",
            "price",
            "amount",
            "code",
            "name",
            "anomaly_type",
            "updated_at",
        ),
        field_types={
            "date": "int",
            "market": "string",
            "ts": "int",
            "price": "float",
            "amount": "float",
            "code": "string",
            "name": "string",
            "anomaly_type": "string",
            "updated_at": "string",
        },
        notes="原 PK 四列压缩为两层 key (date, market:ts:code)",
    ),
    LgdbTable(
        lgdb_name="同花顺大单",
        duckdb_table="ths_big_order_flow",
        group="同花顺采集",
        key_fields=("code", "ts:amount:direction"),
        fields=(
            "code",
            "ts",
            "direction",
            "volume",
            "amount",
            "bid_price",
            "ask_price",
            "updated_at",
        ),
        field_types={
            "code": "string",
            "ts": "int",
            "direction": "int",
            "volume": "float",
            "amount": "float",
            "bid_price": "float",
            "ask_price": "float",
            "updated_at": "string",
        },
        notes="原 PK 四列压缩为两层 key (code, ts:amount:direction)",
    ),
    LgdbTable(
        lgdb_name="同花顺自选",
        duckdb_table="ths_watchlist",
        group="同花顺采集",
        key_fields=("group_id", "code"),
        fields=("group_id", "group_name", "code", "updated_at"),
        field_types={
            "group_id": "int",
            "group_name": "string",
            "code": "string",
            "updated_at": "string",
        },
        notes="与 DuckDB 主键 (group_id, code) 一致",
    ),
    LgdbTable(
        lgdb_name="每日板块情绪",
        duckdb_table="daily_sector_sentiment",
        group="市场情绪",
        key_fields=("date", "sector_code"),
        fields=(
            "date",
            "sector_code",
            "sector_name",
            "board_type",
            "up_count",
            "down_count",
            "limit_up_count",
            "limit_down_count",
            "lead_stock_code",
            "change_pct",
            "source",
        ),
        field_types={
            "date": "string",
            "sector_code": "string",
            "sector_name": "string",
            "board_type": "string",
            "up_count": "int",
            "down_count": "int",
            "limit_up_count": "int",
            "limit_down_count": "int",
            "lead_stock_code": "string",
            "change_pct": "float",
            "source": "string",
        },
        notes="thsdk 板块行情快照，仅当日不可回补",
    ),
    LgdbTable(
        lgdb_name="同花顺行业资金流",
        duckdb_table="ths_hy_moneyflow",
        group="同花顺采集",
        key_fields=("trade_date", "sector_code"),
        fields=(
            "trade_date",
            "sector_code",
            "sector_name",
            "index_value",
            "change_pct",
            "inflow",
            "outflow",
            "net_inflow",
            "company_count",
            "lead_stock",
            "lead_change_pct",
            "lead_price",
            "as_of_time",
            "source",
        ),
        field_types={
            "trade_date": "string",
            "sector_code": "string",
            "sector_name": "string",
            "index_value": "float",
            "change_pct": "float",
            "inflow": "float",
            "outflow": "float",
            "net_inflow": "float",
            "company_count": "int",
            "lead_stock": "string",
            "lead_change_pct": "float",
            "lead_price": "float",
            "as_of_time": "string",
            "source": "string",
        },
        notes="同花顺行业资金流盘中快照；trade_date 为简化交易日，as_of_time 保留实际采集时间",
    ),
)


MIGRATION_GROUPS: Tuple[Dict[str, Any], ...] = (
    {
        "group_name": "行业板块行情",
        "duckdb_tables": ("daily_sectors",),
        "tables": ("每日板块",),
    },
    {
        "group_name": "概念板块行情",
        "duckdb_tables": ("daily_concepts",),
        "tables": ("每日概念",),
    },
    {
        "group_name": "大盘行情",
        "duckdb_tables": ("daily_market",),
        "tables": ("每日大盘",),
    },
    {
        "group_name": "市场情绪",
        "duckdb_tables": ("daily_sentiment",),
        "tables": ("每日情绪",),
    },
    {
        "group_name": "龙虎榜",
        "duckdb_tables": ("daily_lhb",),
        "tables": ("每日龙虎榜",),
    },
    {
        "group_name": "两融日度",
        "duckdb_tables": ("daily_margin",),
        "tables": ("每日两融",),
    },
    {
        "group_name": "ETF 净值",
        "duckdb_tables": ("etf_nav",),
        "tables": ("基金净值",),
    },
    {
        "group_name": "资金流水",
        "duckdb_tables": ("user_account_ledger",),
        "tables": ("资金流水",),
    },
    {
        "group_name": "同花顺采集",
        "duckdb_tables": (
            "ths_auction_anomaly",
            "ths_big_order_flow",
            "ths_watchlist",
        ),
        "tables": ("同花顺竞价异动", "同花顺大单", "同花顺自选"),
    },
)


TABLE_BY_NAME: Dict[str, LgdbTable] = {t.lgdb_name: t for t in CUSTOM_TABLES}


def table_defs_for_group(group_name: str) -> List[LgdbTable]:
    """返回某个迁移组包含的物理表定义。"""
    for group in MIGRATION_GROUPS:
        if group["group_name"] == group_name:
            names = group["tables"]
            return [TABLE_BY_NAME[name] for name in names]  # type: ignore[index]
    return []
