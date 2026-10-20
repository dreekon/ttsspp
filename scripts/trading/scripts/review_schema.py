#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
review_schema.py — 复盘脚本依赖表的幂等建表（DuckDB 版）

背景: 本地 trading_data.db 曾为 SQLite（旧 schema），8/1 迁移 SQLite→DuckDB 时
只迁移了信号脚本+common.py，复盘脚本（daily_board_report / daily_board_review_v4）
依赖的旧表（daily_sectors / daily_concepts / daily_market / north_bound /
market_klines / etf_klines / user_holdings）未在新库中重建；本地库又被空文件覆盖。

本模块提供 ensure_review_schema(conn)：用 CREATE TABLE IF NOT EXISTS 幂等重建
复盘脚本读取的全部依赖表，字段与旧 SQLite schema（docs/data-schema.md）一致。
不改变任何策略/数据逻辑 —— 仅恢复表结构。

用法:
    from review_schema import ensure_review_schema
    with get_conn() as conn:
        ensure_review_schema(conn)
"""

import logging

log = logging.getLogger(__name__)

# 与旧 SQLite schema (docs/data-schema.md) 对齐的建表语句
# 注意: 不设 PRIMARY KEY 的表保持宽松（生产脚本用 INSERT OR REPLACE，无唯一键时退化为普通插入），
#       避免 duckdb 对 NULL 主键的处理差异导致写入失败。
_REVIEW_TABLES = [
    # 板块/概念日行情 —— 生产: trading-agents/scripts/daily_review.py；消费: 两个复盘脚本
    """
    CREATE TABLE IF NOT EXISTS daily_sectors (
        date TEXT,
        sector_name TEXT,
        change_pct REAL,
        capital_flow REAL,
        up_ratio REAL,
        rank INTEGER,
        source TEXT,
        created_at TEXT,
        volume REAL,
        volume_ratio REAL,
        avg_price REAL,
        amount REAL,
        vol_ratio REAL,
        turnover_rate REAL,
        PRIMARY KEY(date, sector_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_concepts (
        date TEXT,
        concept_name TEXT,
        change_pct REAL,
        capital_flow REAL,
        up_ratio REAL,
        rank INTEGER,
        source TEXT,
        created_at TEXT,
        volume REAL,
        volume_ratio REAL,
        avg_price REAL,
        amount REAL,
        vol_ratio REAL,
        turnover_rate REAL,
        PRIMARY KEY(date, concept_name)
    )
    """,
    # 大盘日行情（指数+成交量）—— 生产: daily_review.py
    """
    CREATE TABLE IF NOT EXISTS daily_market (
        date TEXT PRIMARY KEY,
        sh_index REAL,
        sz_index REAL,
        cy_index REAL,
        sh_volume REAL,
        total_volume REAL,
        up_count INTEGER,
        down_count INTEGER,
        limit_up INTEGER,
        limit_down INTEGER,
        created_at TEXT
    )
    """,
    # 情绪/龙虎榜/两融 —— 生产: akshare_collect.py（自带 init_tables，此处兜底）
    """
    CREATE TABLE IF NOT EXISTS daily_sentiment (
        date TEXT PRIMARY KEY,
        limit_up_count INTEGER,
        limit_down_count INTEGER,
        broken_up_count INTEGER,
        strong_count INTEGER,
        up_ratio TEXT,
        activity_score TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_lhb (
        date TEXT, code TEXT, name TEXT,
        reason TEXT, close REAL, chg_pct REAL,
        net_buy REAL,
        PRIMARY KEY(date, code, reason)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_margin (
        date TEXT PRIMARY KEY,
        sh_balance REAL, sz_balance REAL, total_balance REAL
    )
    """,
    # 北向资金（当前无采集源，建表保证查询不崩，输出"数据待采集"）
    """
    CREATE TABLE IF NOT EXISTS north_bound (
        date TEXT PRIMARY KEY,
        sh_net REAL,
        sz_net REAL,
        total_net REAL
    )
    """,
    # 大盘指数K线（market_klines: 沪指000001）
    """
    CREATE TABLE IF NOT EXISTS market_klines (
        index_code TEXT,
        date TEXT,
        open REAL,
        close REAL,
        high REAL,
        low REAL,
        volume REAL,
        PRIMARY KEY(index_code, date)
    )
    """,
    # ETF日K线（旧表名，迁移后统一在 daily_kline；此处保留以兼容复盘脚本读取）
    """
    CREATE TABLE IF NOT EXISTS etf_klines (
        code TEXT,
        date TEXT,
        open REAL,
        close REAL,
        high REAL,
        low REAL,
        volume REAL,
        amount REAL,
        PRIMARY KEY(code, date)
    )
    """,
    # 用户持仓（旧表名；远程库为 v_user_holdings 视图，此处保留空表兼容读取）
    """
    CREATE TABLE IF NOT EXISTS user_holdings (
        id INTEGER,
        snapshot_date TEXT,
        code TEXT,
        name TEXT,
        qty INTEGER,
        avg_cost REAL,
        current_price REAL,
        peak_price REAL,
        drawdown REAL,
        stop_loss REAL,
        original_cost REAL,
        unrealized_pct REAL,
        market_value REAL,
        unrealized_pnl REAL
    )
    """,
]


def ensure_review_schema(conn) -> None:
    """幂等重建复盘脚本依赖的全部表。已存在则跳过，可安全重复调用。

    远程模式保护（2026-08-06 审计 P0-B 修复）：
    远程 StockDB 是共享库，schema 由迁移管理（information_schema 为准），
    禁止在此执行 DDL —— 旧的本地 schema 建表语句会把空表（market_klines /
    etf_klines / user_holdings 等）污染进远程库。远程连接对象由 remote_conn.py
    的 RemoteConn 提供（execute 返回 _RemoteResult），与本地 duckdb 连接区分。
    """
    if type(conn).__name__ == "RemoteConn":
        log.info("ensure_review_schema: 远程模式跳过 DDL（远程库 schema 由迁移管理）")
        return
    for ddl in _REVIEW_TABLES:
        conn.execute(ddl)
