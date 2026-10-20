#!/usr/bin/env python3
"""
全行情ETF动量扫描 — 独立于S8的行业ETF机会探测
用S8 v2c-A相同的动量逻辑，扫描全市场行业/主题ETF
输出候选池供用户参考（S8无信号时可查看）
"""
import sys, os
sys.path.insert(0, '/vol1/1000/appdata/backtest/etf_v7')
import numpy as np
import pandas as pd
from datetime import datetime, date
from common import build_calendar, _weighted_slope

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lgdb_reader as lgdb

# ═══ 行业ETF池（去重后：每板块1只代表，2026-08-13 优化）═══
# 选择标准：跟踪指数最贴切板块主题 + 日均成交额最大（远程StockDB实测）
# 剔除：同板块重复品（同主题不同基金公司发行的ETF）
SECTOR_ETFS = {
    '科技/芯片': ['512480'],
    '新能源':    ['516160'],
    '医药/医疗':  ['512170'],
    '消费':      ['159928'],
    '酒':        ['512690'],
    '证券':      ['512880'],
    '银行':      ['512800'],
    '军工':      ['512660'],
    '有色':      ['512400'],
    '煤炭':      ['515220'],
    '传媒':      ['512980'],
    '游戏':      ['159869'],
    '地产/基建':  ['512200'],
    '通信/5G':   ['515880'],
    '港股/跨境':  ['513180'],
    '红利/价值':  ['510880'],
    '宽基':      ['510050','510180','159901','159919','159845','510500'],
}

# 展平为完整ETF池
ALL_CODES = []
S10_CODES = ['159915','588000','513100','513310','501225',
             '513290','518880','159985','160723','511880']
for codes in SECTOR_ETFS.values():
    for c in codes:
        if c not in S10_CODES and c not in ALL_CODES:
            ALL_CODES.append(c)

NAMES = {}  # Will be filled from DB

def get_etf_names():
    """从 LGDB 日k 获取ETF名称（日k 同构 daily_kline，name 字段）。

    注意：最新交易日行 name 可能为 NULL（采集只写价格），需取最近一条
    非 NULL 名称，否则回退成代码。
    """
    return {c: lgdb.fetch_kline_name(c) for c in ALL_CODES}


def _apply_lgdb_adjust(df, factors):
    """与回测 common._apply_adjust 同口径的前复权；无因子时原样返回。"""
    factors = [f for f in factors if f.get('cum') is not None]
    if not factors:
        return df
    latest_cum = float(factors[-1]['cum'])
    if latest_cum == 1.0:
        return df

    df['_cum'] = 1.0
    for factor in factors:
        d = pd.to_datetime(str(factor['date']), format='%Y%m%d')
        df.loc[df.index >= d, '_cum'] = float(factor['cum'])

    for col in ('open', 'high', 'low', 'close'):
        if col in df.columns:
            df[col] = df[col] * df['_cum'] / latest_cum
    if 'volume' in df.columns:
        df['volume'] = df['volume'] / (df['_cum'] / latest_cum)
    if 'pct_chg' in df.columns:
        df['pct_chg'] = df['close'].pct_change()
    df.drop(columns=['_cum'], inplace=True)
    return df


def load_lgdb_data(codes=None, start='2024-01-01', end=None):
    """从 LGDB 日k 读取 ETF K线，本地构造与回测 load_all_data 一致的 DataFrame。

    LGDB 复权表对部分 ETF 有 cum 因子；有因子时按回测 common.load_all_data
    同口径前复权，无因子的 ETF 保持原始价。日k 字段与 daily_kline 同构。
    """
    if codes is None:
        codes = ALL_CODES
    if end is None:
        end = datetime.now().strftime('%Y-%m-%d')
    all_data = {}
    for code in codes:
        rows = lgdb.fetch_kline_rows(code, start=start, end=end)
        if not rows:
            print(f'  [WARN] {code} 无数据')
            continue
        df = pd.DataFrame(rows)
        df['date'] = pd.to_datetime(df['date'].astype(str), format='%Y%m%d')
        df = df.set_index('date')
        # 只保留策略需要的列；A股ETF近端 source 列缺省时不会影响指标。
        keep = [c for c in ('open', 'high', 'low', 'close', 'volume', 'amount', 'pct_chg') if c in df.columns]
        df = df[keep].sort_index()
        df = _apply_lgdb_adjust(df, lgdb.fetch_adjust_factors(code))
        df['volatility_20'] = df['pct_chg'].rolling(20).std() * 100
        all_data[code] = df
    return all_data

def get_common_data(all_data):
    """为行业ETF计算动量指标（同S8逻辑）"""
    for code, df in all_data.items():
        if len(df) == 0:
            continue
        # 基础动量
        df['mom5'] = df['close'] / df['close'].shift(5) - 1
        df['mom10'] = df['close'] / df['close'].shift(10) - 1
        df['mom20'] = df['close'] / df['close'].shift(20) - 1
        df['pct_chg'] = df['close'].pct_change()
        
        # 20日均量
        df['vol_20_avg'] = df['volume'].rolling(20).mean()
        df['vol_ratio'] = df['volume'] / df['vol_20_avg']
        
        # 加权斜率（S8核心）
        for period in [15, 20, 25]:
            df[f'slope_{period}'] = _weighted_slope(df['close'], period)
        
        # ATR14
        df['tr'] = np.maximum(
            df['high'] - df['low'],
            np.maximum(
                (df['high'] - df['close'].shift(1)).abs(),
                (df['low'] - df['close'].shift(1)).abs()))
        df['atr14'] = df['tr'].rolling(14).mean()
        
        # ADX14（用于市场状态判断）
        df['+dm'] = np.where(
            (df['high'] - df['high'].shift(1) > df['low'].shift(1) - df['low']) & 
            (df['high'] - df['high'].shift(1) > 0),
            df['high'] - df['high'].shift(1), 0.0)
        df['-dm'] = np.where(
            (df['low'].shift(1) - df['low'] > df['high'] - df['high'].shift(1)) & 
            (df['low'].shift(1) - df['low'] > 0),
            df['low'].shift(1) - df['low'], 0.0)
        df['tr_smooth'] = df['tr'].ewm(span=14, adjust=False).mean()
        df['+di'] = 100 * df['+dm'].ewm(span=14, adjust=False).mean() / (df['tr_smooth'] + 1e-12)
        df['-di'] = 100 * df['-dm'].ewm(span=14, adjust=False).mean() / (df['tr_smooth'] + 1e-12)
        df['dx'] = 100 * (df['+di'] - df['-di']).abs() / (df['+di'] + df['-di'] + 1e-12)
        df['adx14'] = df['dx'].ewm(span=14, adjust=False).mean()
        
        # 量价评分
        conditions = [
            (df['pct_chg'] >= 0) & (df['vol_ratio'] > 3.0),
            (df['pct_chg'] >= 0) & (df['vol_ratio'] >= 2.0) & (df['vol_ratio'] <= 3.0),
            (df['pct_chg'] >= 0) & (df['vol_ratio'] >= 1.0) & (df['vol_ratio'] < 2.0),
            (df['pct_chg'] >= 0) & (df['vol_ratio'] < 0.5),
            (df['pct_chg'] < 0) & (df['vol_ratio'] > 3.0),
            (df['pct_chg'] < 0) & (df['vol_ratio'] > 1.5) & (df['vol_ratio'] <= 3.0),
            (df['pct_chg'] < 0) & (df['vol_ratio'] >= 0.8) & (df['vol_ratio'] <= 1.2),
            (df['pct_chg'] < 0) & (df['vol_ratio'] < 0.8),
        ]
        scores = [30, 60, 80, 40, 10, 20, 50, 60]
        df['vp_score'] = np.select(conditions, scores, default=50)

def scan_market(all_data, calendar, asof_date=None):
    """
    全行情扫描：对每只行业ETF运行S8 v2c-A逻辑
    返回按动量排名的候选列表
    """
    if asof_date is None:
        asof_date = calendar[-1]
    else:
        asof_date = pd.Timestamp(asof_date)
    
    candidates = []
    for code, df in all_data.items():
        if df is None or asof_date not in df.index:
            continue
        row = df.loc[asof_date]
        s = row.get('slope_15', np.nan)
        
        if pd.isna(s) or s <= 0:
            continue  # 只考虑上涨趋势的
        
        adx = row.get('adx14', np.nan)
        if pd.isna(adx):
            adx = 25
        
        # ADX分类门槛（同S8 v2c-A）
        if adx > 25:
            thr = 0.085
        elif adx < 20:
            thr = 0.10
        else:
            thr = 0.085
        
        if s >= thr:
            vol_ratio = row.get('vol_ratio', np.nan)
            vp_score = row.get('vp_score', 50)
            atr = row.get('atr14', np.nan)
            volatility = row.get('volatility_20', np.nan)
            
            candidates.append({
                'code': code,
                'name': NAMES.get(code, code),
                'slope_15': s,
                'adx14': adx,
                'vol_ratio': vol_ratio,
                'vp_score': vp_score,
                'atr14': atr,
                'close': row['close'],
                'mom10': row.get('mom10', np.nan),
                'volatility_20': volatility,
            })
    
    # 排序（动量斜率降序）
    candidates.sort(key=lambda x: -x['slope_15'])
    
    return candidates

def format_report(candidates, asof_date, sector_map):
    """格式化成可读报告"""
    today_str = asof_date.strftime('%Y-%m-%d')
    
    lines = [
        f"📊 全行情ETF动量扫描 — {today_str}",
        f"扫描范围: {len(ALL_CODES)}只行业/主题ETF（独立于S10实盘池）",
        f"动量逻辑: S8 v2c-A（15日加权斜率 + ADX分类门槛 + ATR止损）",
        "",
    ]
    
    # 1. 全市场动量排名（动态行数：池子22只，达标数即行数）
    # 2026-08-31 格式修复：直接输出 markdown 表格（原空格对齐被合并器逐行拆成"列1~列8"假表格）
    n_show = min(len(candidates), 20)
    lines.append(f"── 全市场动量 Top {n_show} ──")
    lines.append("| # | 代码 | 名称 | 斜率 | ADX | 量比 | 量价分 | 板块 |")
    lines.append("|---|---|---|---:|---:|---:|---:|---|")
    for i, c in enumerate(candidates[:n_show], 1):
        vr = f"{c['vol_ratio']:.2f}" if pd.notna(c['vol_ratio']) else "N/A"
        vp = f"{c['vp_score']:.0f}" if pd.notna(c['vp_score']) else "N/A"
        sector = sector_map.get(c['code'], '其他') if 'sector_map' in dir() else ''
        lines.append(f"| {i} | {c['code']} | {c['name']} | {c['slope_15']:.3f} | {c['adx14']:.1f} | {vr} | {vp} | {sector} |")

    # 3. 指标备注（2026-08-13 新增：解释 ADX/量比/量价分 含义与口径）
    lines.append("")
    lines.append("📌 指标说明:")
    lines.append("  · ADX14: 趋势强度指标(0~100)。>25 强趋势(可追) | 20~25 过渡 | <20 震荡市(趋势策略易被来回打脸)")
    lines.append("  · 量比: 当日成交量 ÷ 20日均量。>1 放量, <1 缩量, >3 异常巨量(警惕出货)")
    lines.append("  · 量价分: 量价配合打分(0~100)。80=涨+温和放量(最佳) | 60=涨+缩量 | 30=涨+异常巨量")
    lines.append("    10=跌+巨量(最差,出货) | 50=跌+平量 | 20=跌+放量")
    lines.append("  · 斜率: 15日指数加权归一化斜率(S8同口径), 值越大上涨越陡")

    # 2. 与S8对比段已删除（2026-08-13：无信息量，Top表已列全部候选）
    
    return "\n".join(lines)

# ═══ 主入口 ═══
if __name__ == '__main__':
    NAMES = get_etf_names()
    
    # 构建sector_map
    sector_map = {}
    for sector, codes in SECTOR_ETFS.items():
        for c in codes:
            sector_map[c] = sector
    
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 加载数据...")
    all_data = load_lgdb_data(ALL_CODES, start='2024-01-01', end=datetime.now().strftime('%Y-%m-%d'))
    print(f"  加载 {len(all_data)} 只ETF")
    
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 计算动量指标...")
    get_common_data(all_data)
    
    calendar = build_calendar(all_data, start='2024-01-01')
    asof = calendar[-1]
    print(f"  最新交易日: {asof.date()}")
    
    print(f"[{datetime.now().strftime('%H:%M:%S')}] 扫描全市场...")
    candidates = scan_market(all_data, calendar, asof)
    print(f"  候选: {len(candidates)} 只ETF斜率>0")
    print(f"  达标: {sum(1 for c in candidates if c['slope_15'] >= 0.085)} 只斜率>0.085")
    
    report = format_report(candidates, asof, sector_map)
    print("\n" + "=" * 70)
    print(report)
    print("=" * 70)
    
    # 保存到文件
    output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'news')
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, f'market_scan_{datetime.now().strftime("%Y%m%d")}.md')
    with open(output_path, 'w') as f:
        f.write(report)
    print(f"\n已保存: {output_path}")
