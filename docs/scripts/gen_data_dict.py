#!/usr/bin/env python3
"""从真实 parquet 生成 `docs/data-dictionary.md` §四 的字段表。

用法（在仓库根目录）：
    backend/.venv/bin/python docs/scripts/gen_data_dict.py            # 打印到 stdout
    backend/.venv/bin/python docs/scripts/gen_data_dict.py --check     # 校验覆盖，不一致退出 1
    backend/.venv/bin/python docs/scripts/gen_data_dict.py --write     # 原地替换 §四

三类落盘布局都支持：

    date=*/part.parquet                    # 按日分区（kline_*、ext_*/timeseries）
    part.parquet / all.parquet / <名>.parquet   # 单文件（instruments、fund_nav、trading_calendar）
    <子表>/part.parquet                     # 嵌套单表（financials/income 等）

字段名/类型两列必须与磁盘真实结构一致，**不要手改**。新增数据表时脚本会自动发现；
缺中文标签或说明时 `--check` 会报出来，补 `TABLE_LABELS` / `FIELD_DESC` 即可。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import polars as pl

DATA_DIR = Path("data")
DOC_PATH = Path("docs/data-dictionary.md")
SECTION_START = "## 四、本地数据表字段字典"
SECTION_END = "## 五、"

# 不是数据表的目录：缓存/日志/备份/分析产物/维表以外的容器目录。
IGNORED_DIRS = {
    "cache", "logs", "user_data", "backup-staging", "data_sources",
    "research", "archive",
}

# 表名 -> 中文标签
TABLE_LABELS = {
    "kline_daily": "股票日K（原始价）",
    "kline_daily_enriched": "股票日K + 指标",
    "kline_daily_ext": "股票日K 扩展（含估值）",
    "kline_etf_daily": "ETF/LOF 日K（原始价）",
    "kline_etf_enriched": "ETF/LOF 日K + 指标",
    "kline_etf_daily_ext": "ETF/LOF 日K 扩展",
    "kline_etf_minute": "ETF/LOF 分钟K",
    "kline_index_daily": "指数日K",
    "kline_index_enriched": "指数日K + 指标",
    "kline_minute": "股票分钟K",
    "adj_factor": "股票复权因子",
    "adj_factor_etf": "ETF 复权因子",
    "fund_nav": "基金净值（单文件）",
    "user_trades": "用户交易流水（单文件，同花顺历史成交）",
    "instruments": "股票维表",
    "instruments_etf": "ETF/LOF 维表",
    "instruments_index": "指数维表",
    "trading_calendar": "交易日历（单文件）",
    "regime_history": "市场状态/情绪历史（单文件）",
    "mainline_history": "主线排行历史（单文件）",
    "ext_data/ext_gn_ths": "扩展数据：同花顺概念归属（快照）",
    "ext_data/ext_hy_ths": "扩展数据：同花顺行业归属（快照）",
    "ext_data/ext_limit_board": "扩展数据：涨停/跌停/炸板明细",
    "ext_data/ext_market_mood": "扩展数据：市场情绪汇总",
    "ext_data/news_feed": "扩展数据：新闻原文",
    "ext_data/news_count": "扩展数据：每股新闻热度",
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
    "pre_close": "前收盘（口径随表变化，见各表 override）",
    "ref_close": "除权参考价/前一有效收盘（见各表 override）",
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
    "updated_at": "写入时间戳",
    # ── 维表 ──
    "name": "证券名称",
    "exchange": "交易所（SH/SZ/BJ）",
    "region": "地区",
    "type": "证券类型（股票细分）",
    "asset_type": "资产类型（etf/reit/…）",
    "listing_date": "上市日期",
    "total_shares": "总股本（股）",
    "float_shares": "流通股本（股）",
    "tick_size": "最小价格变动单位",
    "limit_up": "涨停价（权威源；≥10000 为「无涨跌停限制」哨兵）",
    "limit_down": "跌停价（权威源；≥10000 为哨兵）",
    "as_of": "该行权威字段的取值日（跨日不继承）",
    "status": "状态（tradable/delisted/suspended/placeholder）",
    "is_tradable": "是否可交易（分母口径）",
    "source_coverage": "源覆盖判定（covered/no_recent_data/provider_unsupported）",
    "is_open": "是否交易日",
    # ── 情绪/主线 ──
    "state": "市场状态标签",
    "score": "状态得分",
    "broken_limit": "炸板数",
    "max_consecutive": "最高连板数",
    "seal_rate": "封板率",
    "up_count": "上涨家数",
    "down_count": "下跌家数",
    "up_ratio": "上涨占比",
    "index_pct": "指数涨跌幅（%）",
    "first_board": "首板数",
    "ge2_count": "≥2 板家数",
    "ge3_count": "≥3 板家数",
    "ge5_count": "≥5 板家数",
    "ladder_completeness": "梯队完整度",
    "promo_rate": "晋级率",
    "phase": "情绪周期阶段",
    "above_ma20_pct": "站上 MA20 占比（%）",
    "total_amount": "全市场成交额（元）",
    "avg_turnover": "平均换手率（%）",
    "avg_pct": "平均涨跌幅（%）",
    "median_pct": "涨跌幅中位数（%）",
    "strong_up_pct": "强势上涨占比（%）",
    "strong_down_pct": "强势下跌占比（%）",
    "profit_score": "赚钱效应分",
    "speculation_score": "投机氛围分",
    "resilience_score": "韧性分",
    "trend_score": "趋势分",
    "promo_pool": "晋级基数",
    "kind": "主线分类",
    "member": "板块/概念成员",
    "limit_up_count": "涨停家数",
    "max_boards": "最高板数",
    "boards_sum": "板数合计",
    "rungs_filled": "已填梯队档位",
    "leader_symbol": "龙头代码",
    "rank": "排名",
    # ── ext：涨停明细 ──
    "limit_type": "limit_up / limit_down / broken",
    "limit_reason": "涨停原因（通达信）",
    "limit_reason_extra": "涨停原因补充",
    "industry": "所属行业",
    "seal_amount": "封单额（元）",
    "limit_time": "首次封板时间",
    "broken_count": "炸板次数",
    "board_level": "当前板数",
    "highest_board_level": "历史最高板数",
    "consecutive_limit_days": "连续涨跌停天数",
    "success_rate": "封板成功率",
    # ── ext：情绪 ──
    "up": "上涨家数",
    "down": "下跌家数",
    "broken": "炸板数",
    "amount_alt": "成交额（备用口径）",
    "hot1": "最热概念 Top1",
    "hot1_count": "Top1 家数",
    "hot2": "最热概念 Top2",
    "hot2_count": "Top2 家数",
    "hot3": "最热概念 Top3",
    "hot3_count": "Top3 家数",
    # ── ext：新闻 ──
    "published_at": "发布时间",
    "category": "新闻分类",
    "feed_title": "RSS 源名称",
    "title": "标题",
    "url": "原文链接",
    "summary": "摘要",
    "hash": "去重哈希",
    "count": "当日该股新闻条数",
    # ── ext：同花顺归属（中文列） ──
    "股票代码": "6 位代码（同花顺原始列）",
    "股票简称": "股票简称（同花顺原始列）",
    "所属概念": "所属概念（可能多值）",
    "所属行业": "所属行业（可能多值）",
    "所属同花顺行业": "所属同花顺行业（可能多值）",
    # ── user_trades ──
    "action": "操作（历史成交写 买入/卖出）",
    "qty": "成交数量（股）",
    "price": "成交均价（元）",
    "fee": "手续费合计（佣金+印花税+其他杂费，元）",
    "cash_balance": "资金余额（元）",
    "position_balance": "股票余额（本表无此列，**恒为 0**，不伪造）",
    "market": "交易市场（沪Ａ/深Ａ）",
    "seq": "流水主键（成交日期+成交时间+成交编号，长度 20~30 位不定）",
}

# 表级字段说明覆盖：同名字段在不同表口径不同时用，优先于 FIELD_DESC。
FIELD_DESC_BY_TABLE = {
    "kline_daily_ext": {
        "pre_close": "原始昨收（不复权；除权日不是 pct_chg 分母，不要用它直接算涨跌幅）",
        "ref_close": "除权参考价：`close/(1+pct_chg/100)`，用于涨跌幅反算",
    },
    "kline_etf_daily_ext": {
        "pre_close": "除权参考价（pct_chg 分母；ETF 复权事件可用 close_{t-1}/pre_close 反推）",
        "ref_close": "与 pre_close 同值（ETF 侧口径一致）",
    },
    "instruments": {
        "limit_up": "权威涨停价；`as_of == 行情日` 才生效，≥10000 表示当日无涨跌停限制",
        "limit_down": "权威跌停价；同上",
    },
    "user_trades": {
        "date": "成交日（**不是**交收日，后者 T+1）",
        "trade_date": "成交日（与 `date` 同值）",
        "code": "6 位代码；资金类流水用 `CASH` 占位",
    },
    "trading_calendar": {
        "date": "自然日",
        "is_open": "是否 A 股交易日",
    },
}


def _is_leaf(path: Path) -> str | None:
    """返回布局类型：single / partition / nested。"""
    if not path.is_dir():
        return None
    names = set(os.listdir(path))
    if "part.parquet" in names or "all.parquet" in names:
        return "single"
    if f"{path.name}.parquet" in names:
        return "single"
    if any(n.startswith("date=") and (path / n / "part.parquet").is_file() for n in names):
        return "partition"
    ts = path / "timeseries"
    if ts.is_dir() and any(
        n.startswith("date=") and (ts / n / "part.parquet").is_file()
        for n in os.listdir(ts)
    ):
        return "timeseries"
    return None


def discover() -> dict[str, str]:
    """扫描 data/ 下所有真实落表的目录，返回 {相对名: 布局}。"""
    found: dict[str, str] = {}
    for name in sorted(os.listdir(DATA_DIR)):
        if name.startswith(".") or name in IGNORED_DIRS:
            continue
        top = DATA_DIR / name
        if not top.is_dir():
            continue
        layout = _is_leaf(top)
        if layout:
            found[name] = layout
            continue
        if name == "ext_data":  # 6 张 ext 表在各自子目录里
            for sub in sorted(os.listdir(top)):
                layout = _is_leaf(top / sub)
                if layout:
                    found[f"ext_data/{sub}"] = layout
            continue
        for sub in sorted(os.listdir(top)):  # 嵌套单表（financials/income 等）
            layout = _is_leaf(top / sub)
            if layout:
                found[f"{name}/{sub}"] = layout
    return found


def _latest_frame(table: str, layout: str) -> tuple[Path | None, int, str]:
    base = DATA_DIR / table
    if layout == "partition":
        days = sorted(
            d for d in os.listdir(base)
            if d.startswith("date=") and (base / d / "part.parquet").is_file()
        )
        if not days:
            return None, 0, ""
        first, last = days[0][5:], days[-1][5:]
        return base / days[-1] / "part.parquet", len(days), f"{first} ~ {last}"
    if layout == "timeseries":
        ts = base / "timeseries"
        days = sorted(
            d for d in os.listdir(ts)
            if d.startswith("date=") and (ts / d / "part.parquet").is_file()
        )
        if not days:
            return None, 0, ""
        first, last = days[0][5:], days[-1][5:]
        return ts / days[-1] / "part.parquet", len(days), f"{first} ~ {last}"
    for candidate in ("all.parquet", "part.parquet", f"{base.name}.parquet"):
        p = base / candidate
        if p.is_file():
            return p, 1, ""
    return None, 0, ""


def render() -> tuple[str, list[str]]:
    """返回 (markdown, 未登记标签的表名列表)。"""
    found = discover()
    unlabeled = [t for t in found if t not in TABLE_LABELS]
    lines = [
        "> 以下表格由 `docs/scripts/gen_data_dict.py` 从真实 parquet 生成，"
        "字段名/类型必须与磁盘一致，**不要手改**。",
        "> 表数 = 磁盘上实际有 parquet 的数据表数（不含 `cache/`、`logs/`、`backup-staging/`、"
        "`research/` 等非数据目录）。",
        "",
    ]
    for table in sorted(found):
        label = TABLE_LABELS.get(table, "（未登记标签）")
        layout = found[table]
        path, parts, span = _latest_frame(table, layout)
        lines.append(f"### `data/{table}/` — {label}\n")
        if path is None:
            lines.append("> 当前无数据（目录存在但无 parquet）\n")
            continue
        df = pl.read_parquet(path)
        if layout in ("partition", "timeseries"):
            lines.append(
                f"分区数 **{parts}**，范围 `{span}`，最新分区 `{path.parent.name}` "
                f"共 {df.height} 行（{layout}）\n"
            )
        else:
            lines.append(f"单文件 `{path.name}`，共 {df.height} 行\n")
        lines.append("| 字段 | 类型 | 说明 |")
        lines.append("| :--- | :--- | :--- |")
        overrides = FIELD_DESC_BY_TABLE.get(table, {})
        for col in df.columns:
            desc = overrides.get(col) or FIELD_DESC.get(col, "")
            lines.append(f"| `{col}` | {df[col].dtype} | {desc} |")
        lines.append("")
    return "\n".join(lines), unlabeled


def write_doc(markdown: str) -> None:
    text = DOC_PATH.read_text(encoding="utf-8")
    start = text.index(SECTION_START)
    end = text.index(SECTION_END, start)
    head = text[:start]
    tail = text[end:]
    DOC_PATH.write_text(
        head + SECTION_START + "\n\n" + markdown + "\n---\n\n" + tail,
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成本地数据表字段字典")
    ap.add_argument("--check", action="store_true", help="只校验覆盖，不输出正文")
    ap.add_argument("--write", action="store_true", help="原地替换 data-dictionary.md §四")
    args = ap.parse_args(argv)

    markdown, unlabeled = render()
    found = discover()
    if args.check:
        print(f"磁盘数据表 {len(found)} 张，已登记标签 {len(found) - len(unlabeled)} 张")
        if unlabeled:
            print("缺标签: " + ", ".join(sorted(unlabeled)))
            return 1
        missing_desc = []
        for table, layout in sorted(found.items()):
            path, _n, _s = _latest_frame(table, layout)
            if path is None:
                continue
            overrides = FIELD_DESC_BY_TABLE.get(table, {})
            cols = pl.read_parquet_schema(path)
            gaps = [c for c in cols if not (overrides.get(c) or FIELD_DESC.get(c))]
            if gaps:
                missing_desc.append(f"{table}: {','.join(gaps)}")
        if missing_desc:
            print("缺字段说明:\n  " + "\n  ".join(missing_desc))
            return 1
        print("✅ 覆盖完整")
        return 0
    if args.write:
        write_doc(markdown)
        print(f"✅ 已写入 {DOC_PATH}（{len(found)} 张表）")
        return 0
    print(markdown)
    return 0


if __name__ == "__main__":
    sys.exit(main())
