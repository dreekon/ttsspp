#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从真实 parquet 生成 `docs/data-dictionary.md` §四 的字段表。

用法（在仓库根目录）：
    backend/.venv/bin/python docs/scripts/gen_data_dict.py

输出到 stdout，人工粘贴进 `docs/data-dictionary.md` §四 替换旧表格，
**不要手改字段名/类型**——这两列必须与磁盘真实结构一致。

新增本地数据表时，在 TABLES 里加一行并在 FIELD_DESC 补字段说明。
"""
import glob
import os

import polars as pl

# 表名 -> 中文标签
TABLES = {
    "kline_daily": "股票日K（原始价）",
    "kline_daily_enriched": "股票日K + 指标",
    "kline_daily_ext": "股票日K 扩展（含估值）",
    "kline_etf_daily": "ETF/LOF 日K（原始价）",
    "kline_etf_enriched": "ETF/LOF 日K + 指标",
    "kline_etf_daily_ext": "ETF/LOF 日K 扩展",
    "kline_index_daily": "指数日K",
    "kline_index_enriched": "指数日K + 指标",
    "kline_minute": "分钟K",
    "adj_factor": "股票复权因子",
    "adj_factor_etf": "ETF 复权因子",
    "fund_nav": "基金净值（单文件）",
    "user_trades": "用户交易流水（单文件，同花顺历史成交）",
}

# 字段 -> 说明（跨表共用；同名字段须口径一致，否则在此写清条件）
FIELD_DESC = {
    "symbol": "TSP 标准代码（如 600519.SH）",
    "code": "6 位原始代码",
    "date": "交易日",
    "datetime": "分钟时间戳",
    "trade_date": "除权发生日",
    "open": "开盘价",
    "high": "最高价",
    "low": "最低价",
    "close": "收盘价（`*_daily`=原始价；`*_enriched`=**前复权**）",
    "raw_close": "收盘价（不复权）",
    "raw_high": "最高价（不复权）",
    "raw_low": "最低价（不复权）",
    "volume": "成交量（**手**）",
    "volume_hand": "成交量（手）",
    "amount": "成交额（元）",
    "quote_ts": "行情时间戳（unix 秒）",
    "turnover_rate": "换手率（%）",
    "turnover": "换手率（%）",
    "consecutive_limit_ups": "连续涨停天数",
    "consecutive_limit_downs": "连续跌停天数",
    "pre_close": "前收盘（**复权口径**，涨跌幅须用此字段算）",
    "pct_chg": "涨跌幅（%），官方口径",
    "amplitude": "振幅（%）",
    "is_st": "是否 ST",
    "vol_ratio": "量比",
    "total_share": "总股本（股）",
    "float_share": "流通股本（股）",
    "total_mv": "总市值（元）",
    "float_mv": "流通市值（元）",
    "pe_ttm": "市盈率 TTM",
    "pb": "市净率",
    "source": "数据来源标记",
    "ex_factor": "除权因子（单事件比值，非累积）",
    "dividend": "每股分红",
    "bonus": "每股送股",
    "allot": "每股配股",
    "allot_price": "配股价",
    "prev_close": "除权前收盘",
    "nav": "单位净值",
    "acc_nav": "累计净值涨幅（%）",
    "created_at": "采集时间戳",
    # ── user_trades（用户交易流水）专用；其余表无同名列，不会串味 ──
    "name": "证券名称",
    "action": "操作（历史成交写 买入/卖出）",
    "qty": "成交数量（股）",
    "price": "成交均价（元）",
    "fee": "手续费合计（佣金+印花税+其他杂费，元）",
    "cash_balance": "资金余额（元）",
    "position_balance": "股票余额（本表无此列，**恒为 0**，不伪造）",
    "market": "交易市场（沪Ａ/深Ａ）",
    "seq": "流水主键（成交日期+成交时间+成交编号，长度 20~30 位不定）",
    "updated_at": "写入时间戳",
}

# 表级字段说明覆盖：同名字段在不同表口径不同时用，优先于 FIELD_DESC。
# 结构 {表名: {字段: 说明}}；只写与 FIELD_DESC 不一致的字段。
FIELD_DESC_BY_TABLE = {
    "user_trades": {
        "date": "成交日（**不是**交收日，后者 T+1）",
        "trade_date": "成交日（与 `date` 同值）",
        "code": "6 位代码；资金类流水用 `CASH` 占位",
    },
}


def render() -> str:
    lines = []
    for t, label in TABLES.items():
        parts = sorted(glob.glob(f"data/{t}/date=*/part.parquet"))
        single = f"data/{t}/all.parquet"
        if not os.path.exists(single):
            single = f"data/{t}/part.parquet"
        f = parts[-1] if parts else (single if os.path.exists(single) else None)
        lines.append(f"### `data/{t}/` — {label}\n")
        if not f:
            lines.append("> 当前无数据\n")
            continue
        d = pl.read_parquet(f)
        if parts:
            latest = os.path.basename(os.path.dirname(f))
            lines.append(f"分区数 **{len(parts)}**，最新分区 `{latest}` 共 {d.height} 行\n")
        else:
            lines.append(f"单文件，共 {d.height} 行\n")
        lines.append("| 字段 | 类型 | 说明 |")
        lines.append("| :--- | :--- | :--- |")
        overrides = FIELD_DESC_BY_TABLE.get(t, {})
        for c in d.columns:
            desc = overrides.get(c) or FIELD_DESC.get(c, '')
            lines.append(f"| `{c}` | {d[c].dtype} | {desc} |")
        lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render())
