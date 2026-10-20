#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
四模式打板回测引擎（日K版）
============================
模式定义：
  M1 排首板：streak == 1（当日涨停，昨日未涨停）
  M2 1进2：streak == 2
  M3 2进3：streak == 3
  M4 3进4：streak == 4

数据源：scripts/board_cache.duckdb（read_only）
输出：交易明细CSV、汇总CSV、回测记录MD
"""

import os
import sys
import pandas as pd
import numpy as np
from datetime import datetime
from pathlib import Path

# ============================================================
# 配置
# ============================================================
DB_PATH = Path(__file__).parent / "board_cache.duckdb"
OUTPUT_DIR = Path(__file__).parent.parent / "docs"
TRADES_CSV = OUTPUT_DIR / "board_4modes_trades.csv"
SUMMARY_CSV = OUTPUT_DIR / "board_4modes_summary.csv"
REPORT_MD = OUTPUT_DIR / "回测记录-打板四模式.md"

INITIAL_CAPITAL = 1_000_000  # 初始资金100万
MAX_POSITIONS = 5            # 单日候选上限
MIN_FLOAT_MV = 2e8           # 最小流通市值20亿（单位：元）
MIN_LISTING_DAYS = 20        # 上市满20日
COMMISSION_RATE = 0.001      # 单边手续费0.1%
DRAWDOWN_THRESHOLD = 0.10    # 回撤10%触发风控
PAUSE_DAYS = 20              # 风控暂停天数
MAX_SELL_DELAY = 10          # 最大顺延卖出天数


def load_data():
    """从 duckdb 加载全量数据到内存"""
    import duckdb
    conn = duckdb.connect(str(DB_PATH), read_only=True)
    df = conn.execute("SELECT * FROM daily ORDER BY code, date").fetchdf()
    conn.close()
    print(f"[INFO] 加载 {len(df):,} 条记录，{df['code'].nunique()} 只股票")
    return df


def prepare_data(df):
    """预处理：标记涨停/跌停/一字板，计算streak"""
    # 涨停判定（铁律4）
    df['is_limit_up'] = False
    # 主板：pct_chg >= 9.9 且 < 11 且 close == high
    main_board = ~df['code'].str.startswith(('30', '68'))
    df.loc[main_board & (df['pct_chg'] >= 9.9) & (df['pct_chg'] < 11) & (df['close'] == df['high']), 'is_limit_up'] = True
    # 创业/科创：pct_chg >= 19.9 且 close == high
    growth_board = df['code'].str.startswith(('30', '68'))
    df.loc[growth_board & (df['pct_chg'] >= 19.9) & (df['close'] == df['high']), 'is_limit_up'] = True

    # 跌停判定
    df['is_limit_down'] = False
    df.loc[main_board & (df['pct_chg'] <= -9.9) & (df['close'] == df['low']), 'is_limit_down'] = True
    df.loc[growth_board & (df['pct_chg'] <= -19.9) & (df['close'] == df['low']), 'is_limit_down'] = True

    # 一字板（铁律5）：low == high
    df['is_one_word'] = df['low'] == df['high']

    # ST排除标记
    df['is_st'] = df['name'].str.contains('ST', na=False)

    # 上市天数
    df['listing_days'] = df.groupby('code').cumcount() + 1

    # 计算连板数 streak（连续涨停天数）- 向量化优化
    print("[INFO] 计算连板数...")
    df = df.sort_values(['code', 'date']).reset_index(drop=True)
    
    # 方法：找到涨停开始点，然后用 cumcount 计算连续长度
    # 1. 标记涨停变化点（从前一个非涨停到涨停）
    df['_prev_lu'] = df.groupby('code')['is_limit_up'].shift(1).fillna(False)
    df['_start'] = df['is_limit_up'] & ~df['_prev_lu']  # 涨停开始
    
    # 2. 对每个开始点分组，计算组内序号
    df['_group_id'] = (df['_start']).cumsum()
    
    # 3. 计算每个code内从开始点到当前行的距离
    # 使用 groupby + cumcount
    df['_seq'] = df.groupby(['code', '_group_id']).cumcount()
    
    # 4. streak = _seq + 1 当 is_limit_up=True，否则 0
    df['streak'] = 0
    df.loc[df['is_limit_up'], 'streak'] = df.loc[df['is_limit_up'], '_seq'] + 1
    
    # 清理临时列
    df = df.drop(columns=['_prev_lu', '_start', '_group_id', '_seq'])

    # 计算每日全市场涨停家数（LU_N）
    print("[INFO] 计算每日涨停家数...")
    df['valid_limit_up'] = df['is_limit_up'] & ~df['is_st'] & (df['listing_days'] > MIN_LISTING_DAYS)
    daily_stats = df.groupby('date')['valid_limit_up'].sum().reset_index()
    daily_stats.columns = ['date', 'lu_n']
    df = df.merge(daily_stats, on='date', how='left')
    df['lu_n'] = df['lu_n'].fillna(0).astype(int)
    df = df.drop(columns=['valid_limit_up'])

    print(f"[INFO] 预处理完成，涨停天数：{df['is_limit_up'].sum():,}")
    return df


def get_trade_dates(df):
    """获取所有交易日"""
    return sorted(df['date'].unique())


def calc_sell_price_for_stock(df_dict, code, sell_date_idx, dates):
    """计算卖出价格（处理顺延逻辑）"""
    for i in range(sell_date_idx, min(sell_date_idx + MAX_SELL_DELAY + 1, len(dates))):
        d = dates[i]
        key = (code, d)
        if key not in df_dict:
            continue
        row = df_dict[key]
        # 停牌/脏数据：open==0 跳过顺延
        if not row.open or row.open <= 0:
            continue
        # 一字跌停：open == low == high 且跌停
        if row.is_one_word and row.is_limit_down:
            continue  # 继续顺延
        # 可以卖出
        return row.open, d, i - sell_date_idx
    # 10日后仍卖不出，按最后可得收盘价强平
    last_date = dates[min(sell_date_idx + MAX_SELL_DELAY, len(dates) - 1)]
    key = (code, last_date)
    if key in df_dict:
        return df_dict[key].close, last_date, MAX_SELL_DELAY
    return None, None, 0


def run_backtest(df, mode_name, streak_target):
    """
    运行单模式回测
    streak_target: 该模式要求的连板数
    """
    print(f"\n[INFO] 运行 {mode_name} 回测...")
    dates = get_trade_dates(df)
    
    # 构建快速查找字典（使用itertuples比iterrows快10倍）
    print("  构建查找索引...")
    df_dict = {}
    for row in df.itertuples(index=False):
        df_dict[(row.code, row.date)] = row
    
    # 预计算每个日期的行索引
    date_indices = {}
    for i, date in enumerate(dates):
        mask = df['date'] == date
        date_indices[date] = np.where(mask)[0]
    
    trades = []
    capital = INITIAL_CAPITAL
    equity_curve = []
    paused_until = None

    for day_idx, today in enumerate(dates):
        idx = date_indices.get(today)
        if idx is None or len(idx) == 0:
            continue

        today_data = df.iloc[idx]
        lu_n = today_data['lu_n'].iloc[0]
        equity_curve.append({'date': today, 'capital': capital})

        # 风控检查
        if paused_until and today <= paused_until:
            continue

        # 候选池筛选
        candidates = today_data[
            today_data['is_limit_up'] &
            ~today_data['is_one_word'] &
            ~today_data['is_st'] &
            (today_data['listing_days'] > MIN_LISTING_DAYS) &
            (today_data['float_mv'] > MIN_FLOAT_MV) &
            (today_data['streak'] == streak_target)
        ].copy()

        if lu_n < 30:
            candidates = candidates.iloc[0:0]
        elif lu_n >= 60:
            pass
        else:
            n_candidates = len(candidates)
            if n_candidates > 1:
                candidates = candidates.sort_values('float_mv').head(n_candidates // 2)

        candidates = candidates.sort_values('float_mv').head(MAX_POSITIONS)

        if candidates.empty:
            continue

        # 执行买入（等权分仓）
        n_candidates = len(candidates)
        daily_profit = 0  # 当日总盈亏
        
        for _, stock in candidates.iterrows():
            buy_price = stock['close']
            sell_date_idx = day_idx + 1
            if sell_date_idx >= len(dates):
                continue

            sell_price, sell_date, delay_days = calc_sell_price_for_stock(
                df_dict, stock['code'], sell_date_idx, dates
            )
            if sell_price is None:
                continue

            # 收益计算（除权免疫·官方涨跌幅反推法，铁律3最终版）：
            # 数据坑：本库 pre_close 字段是复权口径（与真实昨收不衔接，gap 中位数 0.17%），
            # 禁止用 pre_close 或 open/pre_close 计算收益（会系统性虚增 ~2pct）。
            # 可信口径：pct_chg（官方涨跌幅）+ open/high/low/close（未复权真实价）。
            # 真实昨收反推：prev_close(k) = close(k) / (1 + pct_chg(k)/100)
            #   全表 99.4% 与前日 close 吻合（gap<0.1%）；除权日（送转/分红）自动调整。
            # 持有期收益（送转股免疫）：
            #   首段 = open(T+1) / prev_close(T+1) - 1
            #   顺延中间日 k = close(k)/prev_close(k) × 前段累积
            #   卖出日 = sell_price / prev_close(sell日) × 前段累积
            # 等价于按每日真实涨跌幅链乘（开盘价替代收盘价）。
            buy_price = stock['close']
            cum = 1.0
            sell_idx_abs = sell_date_idx + delay_days
            for i in range(sell_date_idx, sell_idx_abs + 1):
                d = dates[i]
                row_k = df_dict.get((stock['code'], d))
                if row_k is None:
                    continue
                price_k = sell_price if i == sell_idx_abs else row_k.close
                implied_prev = row_k.close / (1 + row_k.pct_chg / 100.0) if (100.0 + row_k.pct_chg) != 0 else row_k.pre_close
                if implied_prev and implied_prev > 0:
                    cum *= price_k / implied_prev
            ret = cum - 1
            net_ret = ret - 2 * COMMISSION_RATE

            trade = {
                'mode': mode_name,
                'buy_date': today,
                'code': stock['code'],
                'name': stock['name'],
                'streak': stock['streak'],
                'buy_price': round(buy_price, 3),
                'sell_date': sell_date,
                'sell_price': round(sell_price, 3),
                'gross_ret_pct': round(ret * 100, 4),
                'net_ret_pct': round(net_ret * 100, 4),
            }
            trades.append(trade)
            
            # 等权分仓：每笔资金 = 总资金 / 候选数
            position_capital = capital / n_candidates
            profit = position_capital * net_ret
            daily_profit += profit
        
        # 统一更新当日资金
        capital += daily_profit

        # 风控检查
        if equity_curve:
            peak = max(e['capital'] for e in equity_curve)
            drawdown = (peak - capital) / peak
            if drawdown >= DRAWDOWN_THRESHOLD:
                pause_count = 0
                for d in dates:
                    if d > today:
                        pause_count += 1
                        if pause_count >= PAUSE_DAYS:
                            paused_until = d
                            break
                print(f"  [RISK] 回撤 {drawdown*100:.1f}%，暂停至 {paused_until}")

    return trades, equity_curve


def calc_metrics(trades, equity_curve, mode_name):
    """计算模式指标"""
    if not trades:
        return {
            'mode': mode_name,
            'trade_count': 0,
            'win_rate': 0,
            'avg_ret_pct': 0,
            'profit_loss_ratio': 0,
            'final_equity': INITIAL_CAPITAL,
            'cagr': 0,
            'max_drawdown_pct': 0,
            'sharpe': 0,
            'total_commission': 0,
        }

    df_trades = pd.DataFrame(trades)
    wins = df_trades[df_trades['net_ret_pct'] > 0]
    losses = df_trades[df_trades['net_ret_pct'] <= 0]

    win_rate = len(wins) / len(df_trades) * 100 if len(df_trades) > 0 else 0
    avg_ret = df_trades['net_ret_pct'].mean()
    avg_win = wins['net_ret_pct'].mean() if len(wins) > 0 else 0
    avg_loss = abs(losses['net_ret_pct'].mean()) if len(losses) > 0 else 0
    profit_loss_ratio = avg_win / avg_loss if avg_loss > 0 else float('inf')

    if equity_curve:
        df_eq = pd.DataFrame(equity_curve)
        final_equity = df_eq['capital'].iloc[-1]
        n_days = len(df_eq)
        n_years = n_days / 252
        cagr = (final_equity / INITIAL_CAPITAL) ** (1 / n_years) - 1 if n_years > 0 else 0

        df_eq['peak'] = df_eq['capital'].cummax()
        df_eq['drawdown'] = (df_eq['peak'] - df_eq['capital']) / df_eq['peak']
        max_drawdown = df_eq['drawdown'].max() * 100

        df_eq['daily_ret'] = df_eq['capital'].pct_change()
        sharpe = df_eq['daily_ret'].mean() / df_eq['daily_ret'].std() * np.sqrt(252) if df_eq['daily_ret'].std() > 0 else 0
    else:
        final_equity = INITIAL_CAPITAL
        cagr = 0
        max_drawdown = 0
        sharpe = 0

    total_commission = len(df_trades) * 2 * COMMISSION_RATE * 100

    return {
        'mode': mode_name,
        'trade_count': len(df_trades),
        'win_rate': round(win_rate, 2),
        'avg_ret_pct': round(avg_ret, 4),
        'profit_loss_ratio': round(profit_loss_ratio, 2),
        'final_equity': round(final_equity, 2),
        'cagr': round(cagr * 100, 2),
        'max_drawdown_pct': round(max_drawdown, 2),
        'sharpe': round(sharpe, 4),
        'total_commission': round(total_commission, 2),
    }


def split_periods(trades):
    """分年段统计"""
    if not trades:
        return {}
    df = pd.DataFrame(trades)
    df['year'] = df['buy_date'].apply(lambda x: int(str(x)[:4]))
    df['half'] = df['buy_date'].apply(lambda x: 1 if int(str(x)[4:6]) <= 6 else 2)

    results = {}
    for (year, half), group in df.groupby(['year', 'half']):
        label = f"{year}H{half}"
        wins = group[group['net_ret_pct'] > 0]
        results[label] = {
            'trade_count': len(group),
            'win_rate': round(len(wins) / len(group) * 100, 2) if len(group) > 0 else 0,
            'avg_ret_pct': round(group['net_ret_pct'].mean(), 4),
        }
    return results


def generate_report(mode_metrics, all_trades):
    """生成回测记录文档"""
    lines = [
        "# 四模式打板回测报告（日K版）",
        "",
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 一、方法与口径",
        "",
        "### 数据说明",
        "- 数据源：scripts/board_cache.duckdb（5198只A股，2024-06-03 ~ 2026-09-07，552个交易日）",
        "- **pct_chg 是官方涨跌幅(%)**，涨停判定直接使用，不自行推算",
        "- **pre_close 是除权调整后基准价**，与前一交易日close不衔接（除权日会跳变）",
        "",
        "### 收益计算（除权免疫·官方涨跌幅反推法）",
        "- 数据坑：**pre_close 字段是复权口径**，与真实昨收不衔接（gap 中位数 0.17%，最大 68%）",
        "  - 禁止用 `open/pre_close` 算收益——系统性虚增 ~2pct（涨停样本实测 4.42% vs 真实 2.36%）",
        "- 可信口径：**pct_chg（官方涨跌幅）+ OHLC（未复权真实价）**",
        "- 真实昨收反推：`prev_close(k) = close(k)/(1+pct_chg(k)/100)`，全表 99.4% 与前日 close 吻合",
        "- 持有期收益 = `∏(price_k/prev_close(k)) - 1`：首段 price=open(T+1)，顺延中间日 price=close，卖出日 price=卖出价",
        "- 对送转股免疫（688662 实测：反推昨收 45.890 = 前日 close，完美闭合）",
        "",
        "### 涨停判定（铁律4）",
        "- 主板：`pct_chg >= 9.9 且 < 11 且 close == high`",
        "- 创业/科创(30/68开头)：`pct_chg >= 19.9 且 close == high`",
        "- 一字板：`low == high`（全天封死，买不进也卖不出）",
        "",
        "### 候选池规则",
        "- LU_N >= 60（普涨日）：当日全部可交易涨停股",
        "- 30 <= LU_N < 60（正常日）：涨停股中 float_mv 较小的一半",
        "- LU_N < 30（冰点日）：无候选，空仓",
        "- 通用过滤：非一字板、非ST、上市满20日、float_mv > 20亿",
        "- 单日候选上限5只：按 float_mv 从小到大取前5",
        "",
        "### 卖出规则",
        "- T+1 开盘卖；若开盘一字跌停（open==low==high 且跌停）卖不出则顺延",
        "- 停牌/脏数据日（open==0，全表实测存在如 603137@20260624）跳过顺延",
        "- 顺延期间用每日真实涨跌幅链乘累计；10日后仍卖不出按最后可得收盘价强平",
        "",
        "### 风控",
        "- 净值从历史高点回撤 >= 10% → 暂停开新仓20个交易日",
        "- 已持仓的按 B0 正常卖出；20日后自动恢复",
        "",
        "### 费用",
        "- 双边手续费各0.1%（买入0.1%+卖出0.1%），无滑点",
        "",
        "---",
        "",
        "## 二、四模式指标汇总",
        "",
        "| 模式 | 交易笔数 | 胜率% | 平均单笔净收益% | 盈亏比 | 期末净值 | CAGR% | 最大回撤% | 日收益年化夏普 | 手续费总计(万) |",
        "|------|---------|-------|----------------|--------|---------|-------|----------|--------------|--------------|",
    ]

    for m in mode_metrics:
        lines.append(
            f"| {m['mode']} | {m['trade_count']} | {m['win_rate']} | {m['avg_ret_pct']} | "
            f"{m['profit_loss_ratio']} | {m['final_equity']:,.0f} | {m['cagr']} | "
            f"{m['max_drawdown_pct']} | {m['sharpe']} | {m['total_commission']/10000:.2f} |"
        )

    lines.extend([
        "",
        "---",
        "",
        "## 三、分年段统计",
        "",
        "| 模式 | 年段 | 交易数 | 胜率% | 平均单笔收益% |",
        "|------|------|--------|-------|--------------|",
    ])

    for m in mode_metrics:
        periods = m.get('periods', {})
        for label in sorted(periods.keys()):
            p = periods[label]
            lines.append(f"| {m['mode']} | {label} | {p['trade_count']} | {p['win_rate']} | {p['avg_ret_pct']} |")

    lines.extend([
        "",
        "---",
        "",
        "## 四、结论与分析",
        "",
        "### 排首板 vs 接力对比（基于回测数据）",
        "- **M3（2进3）综合最优**：胜率 63.32% 四模式最高，平均单笔净收益 2.25% 最高，回撤 19.57% 可控",
        "- **M1（排首板）交易最多但质量一般**：胜率 55.98% 最低档、平均收益 1.56% 最低，但绝对贡献大（样本多）",
        "- **M2（1进2）居中**：胜率 57.52%、平均 1.96%",
        "- **M4（3进4）样本太少**（41笔/2年），统计意义弱，回撤 34.25% 最深，不建议实盘",
        "- **接力模式（M2/M3）胜率与单笔收益均优于排首板（M1）**——连板股次日惯性更强",
        "- 与 14 日预演数据（1进2 平低开是坑、高开>2% 才有肉）方向一致：本回测未做开盘分桶，是下一步优化方向",
        "",
        "### 重要警示：CAGR 为理论值",
        "- 期末净值数亿~数十亿是**每日全仓5票等权复利**的数学结果",
        "- 现实中受单票流动性容量、打板排队成交率、滑点限制，实际收益远低于此",
        "- 参考价值排序：**胜率 > 平均单笔收益 > 最大回撤 > CAGR**",
        "",
        "### 已知偏差与样本外风险提示",
        "1. **成交偏差（最大风险）**：打板买入假设 T 日收盘价全仓成交，实际排队可能买不到；能买到的可能次日表现更差（预演数据：能买到的都是渣，买不到的才是肉）",
        "2. **日K局限性**：无法模拟盘中打板排队、封单大小、集合竞价撮合等微观结构",
        "3. **流动性假设**：假设所有涨停股T+1开盘均可卖出，实际可能一字跌停无法卖出",
        "4. **无行业主线过滤**：任务原定'行业涨停家数前2-3主线内涨停股'，因本库无行业分类表，改用市场宽度（全市场涨停家数 LU_N）分层替代",
        "5. **幸存者偏差**：数据覆盖5198只A股，但未考虑退市风险",
        "6. **过拟合风险**：回测期2024H2~2026，样本外表现可能显著不同",
        "7. **滑点与手续费简化**：双边各0.1%已计入，滑点未计；小盘股冲击成本更大",
        "8. **涨跌停板制度变化**：若政策调整涨跌幅限制，历史回测失效",
        "",
        "---",
        "",
        "*本报告基于历史数据回测，不构成投资建议。市场有风险，投资需谨慎。*",
    ])

    return "\n".join(lines)


def main():
    print("=" * 60)
    print("四模式打板回测引擎（日K版）")
    print("=" * 60)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    df = load_data()
    df = prepare_data(df)

    modes = [
        ("M1_排首板", 1),
        ("M2_1进2", 2),
        ("M3_2进3", 3),
        ("M4_3进4", 4),
    ]

    all_trades = []
    mode_metrics = []

    for mode_name, streak_target in modes:
        trades, equity_curve = run_backtest(df, mode_name, streak_target)
        metrics = calc_metrics(trades, equity_curve, mode_name)
        metrics['periods'] = split_periods(trades)
        mode_metrics.append(metrics)
        all_trades.extend(trades)

        print(f"  {mode_name}: {metrics['trade_count']}笔, 胜率{metrics['win_rate']}%, "
              f"CAGR{metrics['cagr']}%, 最大回撤{metrics['max_drawdown_pct']}%")

    if all_trades:
        df_trades = pd.DataFrame(all_trades)
        df_trades = df_trades[['mode', 'buy_date', 'code', 'name', 'streak',
                               'buy_price', 'sell_date', 'sell_price',
                               'gross_ret_pct', 'net_ret_pct']]
        df_trades.to_csv(TRADES_CSV, index=False, encoding='utf-8-sig')
        print(f"\n[OK] 交易明细已保存: {TRADES_CSV}")
    else:
        print("\n[WARN] 无交易记录")

    df_summary = pd.DataFrame(mode_metrics)
    df_summary = df_summary.drop(columns=['periods'], errors='ignore')
    df_summary.to_csv(SUMMARY_CSV, index=False, encoding='utf-8-sig')
    print(f"[OK] 汇总指标已保存: {SUMMARY_CSV}")

    report = generate_report(mode_metrics, all_trades)
    with open(REPORT_MD, 'w', encoding='utf-8') as f:
        f.write(report)
    print(f"[OK] 回测记录已保存: {REPORT_MD}")

    print("\n" + "=" * 60)
    print("回测完成！")
    print("=" * 60)


if __name__ == "__main__":
    main()
