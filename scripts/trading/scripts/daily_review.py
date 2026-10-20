#!/usr/bin/env python3
"""
A股收盘复盘脚本 — 每日15:30运行
==================================
不报流水账，只给可操作结论：
1. 主线追踪：资金流入+上涨占比判断真主线
2. 龙头买点：主线龙头用mootdx K线做缠论买点判断
3. 涨停梯队：今日涨停分析（从板块领涨股提取）
4. 风险预警：冲高回落陷阱
5. 明日关注：具体股票+代码+入场区间+止损+目标
6. 持仓监控：读取 ~/.hermes/holdings.json 盯止损止盈

同时负责：
- 采集概念板块数据（同花顺 #gnSection JSON）
- 将行业板块+概念板块+大盘数据写入本地SQLite
  (供ETF跟踪等下游使用，避免重复采集)

数据源：mootdx(K线) + 同花顺(板块+概念) + 腾讯(实时行情)
"""

import sys, os, json, time, re
from datetime import datetime, timedelta
from collections import defaultdict

# ── 路径设置 ──────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
sys.path.insert(0, PROJECT_DIR)

# 激活 venv
venv = os.path.join(PROJECT_DIR, '.venv', 'bin', 'activate_this.py')
if os.path.exists(venv):
    exec(open(venv).read(), {'__file__': venv})

import requests
import duckdb

# 复盘/板块依赖表结构（幂等重建，防止本地库被覆盖后写入失败）
sys.path.insert(0, "/home/admin/projects/trading/scripts")
from review_schema import ensure_review_schema

# ── 配置 ──────────────────────────────────────────────────
HOLDINGS_FILE = os.path.expanduser("~/.hermes/holdings.json")
DATA_CACHE_DIR = os.path.expanduser("~/.hermes/stock_cache")
TRADING_DB = "/home/admin/projects/data/trading_data.db"

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
_session = requests.Session()
_session.headers.update({"User-Agent": _UA})

# ── 数据获取 ──────────────────────────────────────────────

def get_sector_data():
    """同花顺行业板块数据（正则解析，无外部依赖）"""
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "http://q.10jqka.com.cn/",
    }
    try:
        r = _session.get("http://q.10jqka.com.cn/thshy/", headers=headers, timeout=15)
        r.encoding = "gbk"
        html = r.text
    except Exception as e:
        print(f"[板块数据获取失败] {e}", file=sys.stderr)
        return []

    result = []
    tables = re.findall(r'<tbody[^>]*>(.*?)</tbody>', html, re.DOTALL)
    if not tables:
        return result

    trs = re.findall(r'<tr[^>]*>(.*?)</tr>', tables[0], re.DOTALL)
    for tr in trs:
        tds = re.findall(r'<td[^>]*>(.*?)</td>', tr, re.DOTALL)
        if len(tds) < 8:
            continue

        vals = [re.sub(r'<[^>]+>', '', td).strip() for td in tds]

        # 提取领涨股代码和名称（从链接中）
        lead_code = ""
        lead_name = ""
        for td in tds:
            links = re.findall(r'<a[^>]*href="([^"]*)"[^>]*>([^<]+)</a>', td)
            for href, text in links:
                if '/stockpage.10jqka.com.cn/' in href:
                    lead_code = href.split('/')[-2]
                    lead_name = text.strip()
                    break
            if lead_code:
                break

        try:
            # 板块代码: 从行内链接提取真实 881xxx（2026-08-11 修复：之前 fallback THSY 序号导致跨天断裂）
            m_code = re.search(r'q\.10jqka\.com\.cn/thshy/detail/code/(\d+)/', tr)
            code = m_code.group(1) if m_code else f"THSY{len(result):03d}"
            # 同花顺列结构：0序号 1板块 2涨跌幅 3成交量(万手) 4成交额(亿) 5净流入(亿) 6上涨 7下跌 8均价(元) 9领涨股 10价格 11涨幅
            result.append({
                "code": code,
                "name": vals[1],
                "chg": float(vals[2]),
                "volume_wan": float(vals[3]) if vals[3] and vals[3] != '--' else 0,  # 总成交量(万手)
                "amount_yi": float(vals[4]) if vals[4] and vals[4] != '--' else 0,   # 总成交额(亿)
                "flow": float(vals[5]) * 10000 if vals[5] and vals[5] != '--' else 0,  # 净流入(亿元)→万
                "up_count": int(vals[6]),
                "down_count": int(vals[7]),
                "avg_price": float(vals[8]) if len(vals) > 8 and vals[8] and vals[8] != '--' else 0,  # 均价(元)
                "lead_stock": lead_name if lead_name else vals[9] if len(vals) > 9 else "",
                "lead_price": vals[10] if len(vals) > 10 else "0",
                "lead_chg": vals[11] if len(vals) > 11 else "0",
                "lead_code": lead_code,
            })
        except (ValueError, IndexError):
            continue
    return result


def get_stock_realtime(codes):
    """腾讯实时行情"""
    if not codes:
        return {}
    result = {}
    for i in range(0, len(codes), 50):
        batch = codes[i:i+50]
        queries = []
        for code in batch:
            if code.startswith('6'):
                queries.append(f'sh{code}')
            else:
                queries.append(f'sz{code}')
        url = f"http://qt.gtimg.cn/q={','.join(queries)}"
        try:
            r = _session.get(url, timeout=10)
            r.encoding = 'gbk'
            for line in r.text.strip().split(';'):
                line = line.strip()
                if not line or '~' not in line:
                    continue
                parts = line.split('~')
                if len(parts) < 35:
                    continue
                code = parts[2]
                result[code] = {
                    "name": parts[1],
                    "price": float(parts[3]) if parts[3] else 0,          # 最新价(元)
                    "prev_close": float(parts[4]) if parts[4] else 0,     # 昨收(元)
                    "chg_pct": float(parts[32]) if parts[32] else 0,      # 涨跌幅(%)
                    "turnover": float(parts[38]) if parts[38] else 0,     # 换手率(%)
                    "volume": float(parts[36]) if parts[36] else 0,       # 成交量(手)
                    "amount": float(parts[37]) if parts[37] else 0,       # 成交额(万)
                    "high": float(parts[33]) if parts[33] else 0,         # 最高(元)
                    "low": float(parts[34]) if parts[34] else 0,          # 最低(元)
                    "pe": float(parts[39]) if parts[39] and parts[39] != '-' else 0,  # 市盈率(动)
                    "total_mv": float(parts[45]) if len(parts) > 45 and parts[45] else 0,  # 总市值(亿)
                }
        except Exception as e:
            print(f"[行情获取失败] {e}", file=sys.stderr)
    return result


_tdx_client = None

def get_klines(code, count=120):
    """mootdx 日K线"""
    global _tdx_client
    try:
        if _tdx_client is None:
            from mootdx.quotes import Quotes
            _tdx_client = Quotes.factory(market='std')
        data = _tdx_client.bars(symbol=code, frequency=9, count=count)
        if data is None or len(data) == 0:
            return []
        klines = []
        for _, row in data.iterrows():
            klines.append({
                "date": str(row.get('datetime', ''))[:10],
                "open": float(row['open']),
                "close": float(row['close']),
                "high": float(row['high']),
                "low": float(row['low']),
                "volume": float(row['volume']),
            })
        return klines
    except Exception as e:
        print(f"[K线获取失败 {code}] {e}", file=sys.stderr)
        return []


def get_market_breadth():
    """大盘指数"""
    try:
        r = _session.get("http://qt.gtimg.cn/q=sh000001,sz399001,sz399006", timeout=10)
        r.encoding = 'gbk'
        indices = {}
        for line in r.text.strip().split(';'):
            if '~' not in line:
                continue
            parts = line.split('~')
            if len(parts) > 35:
                name = parts[1]
                indices[name] = {
                    "name": name,
                    "price": float(parts[3]) if parts[3] else 0,
                    "chg_pct": float(parts[32]) if parts[32] else 0,
                }
        return indices
    except:
        return {}


# ── 概念板块采集（同花顺） ────────────────────────────────

def get_concept_data():
    """同花顺概念板块数据（#gnSection JSON）"""
    url = "https://q.10jqka.com.cn/gn/"
    try:
        r = _session.get(url, timeout=15)
        r.encoding = "gbk"
        html = r.text
    except Exception as e:
        print(f"[概念板块获取失败] {e}", file=sys.stderr)
        return []

    match = re.search(r'<input[^>]*id="gnSection"[^>]*value=\'(.*?)\'', html, re.DOTALL)
    if not match:
        print("[概念板块] 未找到 gnSection 数据", file=sys.stderr)
        return []

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as e:
        print(f"[概念板块JSON解析失败] {e}", file=sys.stderr)
        return []

    # 代码映射: 页面链接 /gn/detail/code/30xxxx/ + 名称（2026-08-11 修复：gnSection 无真实代码；scheme-agnostic 正则）
    code_map = {}
    for c, n in re.findall(r'<a[^>]*href="[^"]*q\.10jqka\.com\.cn/gn/detail/code/(\d+)/"[^>]*>([^<]+)</a>', html):
        if n not in code_map:
            code_map[n] = c

    result = []
    for k, v in data.items():
        result.append({
            "code": code_map.get(v.get("platename", ""), v.get("platecode", f"GN{len(result):03d}")),
            "name": v.get("platename", ""),
            "pct": float(v.get("199112", 0)),
            "flow": float(v.get("zjjlr", 0)),
            "up_ratio": float(v.get("zfl", 0)),
        })
    print(f"[概念板块] {len(result)} 个概念")
    return result


# ── 量能数据采集（东方财富） ─────────────────────────────

def get_sector_volume_data():
    """从东方财富获取行业板块成交量数据"""
    url = "https://push2.eastmoney.com/api/qt/clist/get"
    params = {
        "pn": "1", "pz": "56", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        "fs": "m:90+t:2",
        "fields": "f2,f3,f5,f6,f12,f14",
    }
    try:
        r = _session.get(url, params=params, timeout=15)
        data = r.json()
        items = data.get("data", {}).get("diff", [])
        result = {}
        for item in items:
            name = item.get("f14", "")
            vol = item.get("f5", 0) or 0      # 成交量(手)
            amt = item.get("f6", 0) or 0       # 成交额(万元)
            result[name] = {"volume": vol, "amount": amt}
        return result
    except Exception as e:
        print(f"[量能数据获取失败(行业)] {e}", file=sys.stderr)
        return {}


def get_concept_volume_data():
    """从东方财富获取概念板块成交量数据"""
    url = "https://push2.eastmoney.com/api/qt/clist/get"
    params = {
        "pn": "1", "pz": "300", "po": "1", "np": "1",
        "ut": "bd1d9ddb04089700cf9c27f6f7426281",
        "fltt": "2", "invt": "2", "fid": "f3",
        "fs": "m:90+t:3",
        "fields": "f2,f3,f5,f6,f12,f14",
    }
    try:
        r = _session.get(url, params=params, timeout=15)
        data = r.json()
        items = data.get("data", {}).get("diff", [])
        result = {}
        for item in items:
            name = item.get("f14", "")
            vol = item.get("f5", 0) or 0
            amt = item.get("f6", 0) or 0
            result[name] = {"volume": vol, "amount": amt}
        return result
    except Exception as e:
        print(f"[量能数据获取失败(概念)] {e}", file=sys.stderr)
        return {}


# ── SQLite写入 ────────────────────────────────────────────

def save_to_sqlite(trade_date, sectors, concepts, indices, sector_volumes=None, concept_volumes=None):
    """将板块/概念/大盘数据写入本地DuckDB（原SQLite实现，迁移后改duckdb）"""
    if not os.path.exists(TRADING_DB):
        print(f"[SQLite] 数据库不存在: {TRADING_DB}")
        return
    try:
        conn = duckdb.connect(TRADING_DB)
        ensure_review_schema(conn)

        # 大盘
        sh = indices.get('上证指数', {})
        sz = indices.get('深证成指', {})
        cy = indices.get('创业板指', {})
        conn.execute(
            "INSERT OR REPLACE INTO daily_market (date, sh_index, sz_index, cy_index) VALUES (?, ?, ?, ?)",
            (trade_date, sh.get('price', 0), sz.get('price', 0), cy.get('price', 0))
        )

        # 计算板块量比：今日成交量 / 过去5日平均成交量
        def calc_vol_ratio(table, name_col, name, today_vol):
            """查询过去5日的平均成交量，计算量比"""
            if today_vol <= 0:
                return 0
            try:
                cursor = conn.execute(
                    f"SELECT volume FROM {table} WHERE {name_col}=? AND date < ? AND volume > 0 ORDER BY date DESC LIMIT 5",
                    (name, trade_date)
                )
                vols = [r[0] for r in cursor.fetchall()]
                if len(vols) >= 3:  # 至少3天历史数据才算
                    avg5 = sum(vols) / len(vols)
                    return round(today_vol / avg5, 2) if avg5 > 0 else 0
                return 0
            except:
                return 0

        # 行业板块
        if sector_volumes is None:
            sector_volumes = {}
        for i, s in enumerate(sectors):
            total = s.get('up_count', 0) + s.get('down_count', 0)
            up_ratio = round(s['up_count'] / total * 100, 1) if total > 0 else 0
            # 量能数据（优先用同花顺原生解析的值，东财fallback）
            vol_info = sector_volumes.get(s['name'], {})
            volume = s.get('volume_wan', 0) * 10000 if s.get('volume_wan') else vol_info.get('volume', 0)  # 手
            amount = s.get('amount_yi', 0) if s.get('amount_yi') else vol_info.get('amount', 0)  # 亿
            avg_price = s.get('avg_price', 0)  # 均价(元)
            vr = calc_vol_ratio('daily_sectors', 'sector_name', s['name'], volume)
            conn.execute(
                "INSERT OR REPLACE INTO daily_sectors (date, sector_name, change_pct, capital_flow, up_ratio, rank, source, volume, amount, avg_price, vol_ratio) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_date, s['name'], s['chg'], s['flow'] / 10000, up_ratio, i + 1, "10jqka", volume, amount, avg_price, vr)
            )

        # 概念板块
        if concept_volumes is None:
            concept_volumes = {}
        for i, c in enumerate(concepts):
            vol_info = concept_volumes.get(c['name'], {})
            volume = vol_info.get('volume', 0)
            amount = vol_info.get('amount', 0)
            vr = calc_vol_ratio('daily_concepts', 'concept_name', c['name'], volume)
            conn.execute(
                "INSERT OR REPLACE INTO daily_concepts (date, concept_name, change_pct, capital_flow, up_ratio, rank, source, volume, amount, turnover_rate, vol_ratio) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trade_date, c['name'], c['pct'], c['flow'], c['up_ratio'], i + 1, "10jqka", volume, amount, 0, vr)
            )

        conn.commit()
        conn.close()
        print(f"[SQLite] 写入完成: 大盘+{len(sectors)}板块+{len(concepts)}概念")
    except Exception as e:
        print(f"[SQLite写入失败] {e}", file=sys.stderr)


# ── 缠论分析 ──────────────────────────────────────────────

def analyze_chan(klines):
    """
    简化版缠论买点判断
    返回: {signal, position, ma5, ma10, ma20, ma60, stop_loss, target, vol_ratio}
    """
    if len(klines) < 60:
        return None

    closes = [k['close'] for k in klines]
    highs = [k['high'] for k in klines]
    lows = [k['low'] for k in klines]
    volumes = [k['volume'] for k in klines]

    ma5 = sum(closes[-5:]) / 5
    ma10 = sum(closes[-10:]) / 10
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60

    current = closes[-1]

    high20 = max(highs[-20:])
    low20 = min(lows[-20:])
    high60 = max(highs[-60:])
    low60 = min(lows[-60:])

    pos_pct = (current - low60) / (high60 - low60) * 100 if high60 != low60 else 50

    vol5 = sum(volumes[-5:]) / 5
    vol20 = sum(volumes[-20:]) / 20
    vol_ratio = vol5 / vol20 if vol20 > 0 else 1

    # MACD 简化
    ema12 = current
    ema26 = current
    for i in range(len(closes)):
        ema12 = closes[i] * (2/13) + ema12 * (11/13)
        ema26 = closes[i] * (2/27) + ema26 * (25/27)
    dif = ema12 - ema26

    signal = "观望"
    stop_loss = 0
    target = 0

    # 一买：趋势下跌后背驰（DIF上穿零轴 + 价格在低位 + 放量）
    if pos_pct < 30 and dif > 0 and closes[-1] > closes[-2] and vol_ratio > 1.2:
        signal = "一买(背驰反弹)"
        stop_loss = low20 * 0.97
        target = current * 1.15

    # 二买：回踩不破前低（价格回调到MA20附近企稳 + MA5上穿MA10）
    elif ma5 > ma10 and abs(current - ma20) / ma20 < 0.03 and pos_pct < 60:
        if closes[-1] > closes[-2] and closes[-2] < closes[-3]:
            signal = "二买(回踩企稳)"
            stop_loss = min(lows[-5:]) * 0.97
            target = high20 * 1.05

    # 三买：突破后回踩不破（价格在MA20上方 + 放量突破近期高点后缩量回踩）
    elif current > ma20 > ma60 and ma5 > ma10:
        if closes[-1] < closes[-2] and vol_ratio < 0.8:
            signal = "三买(突破回踩)"
            stop_loss = ma20 * 0.97
            target = current * 1.12

    # 高位预警
    if pos_pct > 80:
        signal = "高位(注意风险)"
        stop_loss = ma10
        target = 0

    # 顶背离预警
    if current > high20 * 0.98 and dif < 0 and vol_ratio < 0.7:
        signal = "顶背离(可能见顶)"

    return {
        "signal": signal,
        "position": pos_pct,
        "ma5": ma5, "ma10": ma10, "ma20": ma20, "ma60": ma60,
        "stop_loss": stop_loss,
        "target": target,
        "vol_ratio": vol_ratio,
        "current": current,
    }


# ── 分析逻辑 ──────────────────────────────────────────────

def analyze_mainline(sectors, top_n=8):
    """主线追踪：资金连续性 + 上涨占比"""
    if not sectors:
        return []

    mainlines = []
    for s in sectors:
        score = 0
        reasons = []

        if s['chg'] > 3 and s['flow'] > 0:
            score += 20
            reasons.append("涨幅>3%+资金流入")

        if s['flow'] > 50000:  # 万 → 5亿
            score += 30
            reasons.append(f"净流入{s['flow']/10000:.1f}亿")

        total = s['up_count'] + s['down_count']
        if total > 0 and s['up_count'] / total > 0.6:
            score += 20
            reasons.append(f"上涨占比{s['up_count']}/{total}")

        if 2 < s['chg'] < 12:
            score += 10
            reasons.append("涨幅适中")

        if s in sectors[:10]:
            score += 10

        if score >= 40:
            mainlines.append({
                **s,
                "score": score,
                "reasons": reasons,
            })

    return sorted(mainlines, key=lambda x: x['score'], reverse=True)[:top_n]


def analyze_dragons(mainlines):
    """对主线龙头用mootdx K线做缠论分析"""
    results = []
    for ml in mainlines[:5]:
        code = ml.get('lead_code', '')
        name = ml.get('lead_stock', '')
        price_str = ml.get('lead_price', '')

        chan = None
        if code and len(code) == 6:
            klines = get_klines(code, 120)
            if klines:
                chan = analyze_chan(klines)

        entry = {
            "sector": ml['name'],
            "stock_name": name,
            "stock_code": code,
            "stock_price": price_str,
            "sector_score": ml['score'],
            "chan": chan,
        }
        results.append(entry)
    return results


def load_holdings():
    """读取持仓配置"""
    if not os.path.exists(HOLDINGS_FILE):
        return []
    try:
        with open(HOLDINGS_FILE) as f:
            return json.load(f)
    except:
        return []


def check_holdings(holdings):
    """检查持仓的止损止盈是否触发"""
    if not holdings:
        return []

    codes = [h['code'] for h in holdings]
    rt = get_stock_realtime(codes)

    alerts = []
    for h in holdings:
        code = h['code']
        name = h.get('name', code)
        stop_loss = h.get('stop_loss', 0)
        target = h.get('target', 0)
        cost = h.get('cost', 0)

        info = rt.get(code, {})
        price = info.get('price', 0)
        if price == 0:
            continue

        chg_from_cost = (price / cost - 1) * 100 if cost > 0 else 0

        alert = {
            "code": code,
            "name": name,
            "price": price,
            "cost": cost,
            "chg_from_cost": chg_from_cost,
            "stop_loss": stop_loss,
            "target": target,
            "triggered": None,
        }

        if stop_loss > 0 and price <= stop_loss:
            alert['triggered'] = "STOP_LOSS"
        elif target > 0 and price >= target:
            alert['triggered'] = "TARGET"

        alerts.append(alert)

    return alerts


# ── 报告生成 ──────────────────────────────────────────────

def generate_report():
    now = datetime.now()
    is_friday = now.weekday() == 4

    print("=" * 60)
    print(f"📊 A股收盘复盘 | {now.strftime('%Y-%m-%d %A')}")
    print("=" * 60)

    # 1. 大盘温度
    indices = get_market_breadth()
    market_status = "震荡"
    if indices:
        print("\n📈 大盘温度")
        print("─" * 40)
        for key, idx in indices.items():
            icon = "🔴" if idx['chg_pct'] > 0 else "🟢"
            print(f"  {icon} {idx['name']}: {idx['price']:.2f} ({idx['chg_pct']:+.2f}%)")

        sh = indices.get('上证指数', {})
        sz = indices.get('深证成指', {})
        if sh.get('chg_pct', 0) > 0.5 and sz.get('chg_pct', 0) > 0.5:
            market_status = "强势"
        elif sh.get('chg_pct', 0) < -0.5 and sz.get('chg_pct', 0) < -0.5:
            market_status = "弱势"
        print(f"\n  市场状态: {market_status}")

    # 2. 主线追踪
    sectors = get_sector_data()
    mainlines = analyze_mainline(sectors)

    # 2.5 概念板块采集 + 量能数据采集 + SQLite持久化
    concepts = get_concept_data()
    sector_volumes = get_sector_volume_data()
    concept_volumes = get_concept_volume_data()
    trade_date = now.strftime('%Y-%m-%d')
    save_to_sqlite(trade_date, sectors, concepts, indices, sector_volumes, concept_volumes)

    print("\n🔥 主线板块（资金+上涨占比）")
    print("─" * 40)
    if mainlines:
        for i, ml in enumerate(mainlines, 1):
            flow_yi = ml['flow'] / 10000
            total = ml['up_count'] + ml['down_count']
            up_ratio = ml['up_count'] / total * 100 if total > 0 else 0
            print(f"  {i}. {ml['name']}  涨幅:{ml['chg']:+.2f}%  净流入:{flow_yi:+.1f}亿")
            print(f"     上涨:{ml['up_count']}/{total}({up_ratio:.0f}%)  领涨:{ml['lead_stock']}({ml['lead_price']})")
            print(f"     逻辑: {' + '.join(ml['reasons'])}")
    else:
        print("  今日无明显主线，观望为主")

    # 3. 涨停梯队 — 从板块领涨股提取涨停股
    print("\n📋 涨停梯队")
    print("─" * 40)
    zt_stocks = []
    for s in sectors:
        try:
            chg = float(s.get('lead_chg', 0))
            if chg >= 9.5:
                zt_stocks.append({
                    "name": s['lead_stock'],
                    "code": s.get('lead_code', ''),
                    "price": s['lead_price'],
                    "chg": chg,
                    "sector": s['name'],
                })
        except:
            pass

    # 也检查涨幅极端的（可能是新股）
    zt_stocks = [z for z in zt_stocks if z['chg'] < 500]  # 排除新股

    if zt_stocks:
        print(f"  涨停龙头: {len(zt_stocks)}只")
        for z in zt_stocks[:15]:
            code_str = f" {z['code']}" if z['code'] else ""
            print(f"    🔴 {z['name']}{code_str}  {z['price']}元  [{z['sector']}]")
    else:
        print("  今日无涨停")

    # 4. 龙头缠论分析
    print("\n🎯 龙头买点分析（缠论）")
    print("─" * 40)
    dragons = analyze_dragons(mainlines)
    has_signal = False
    for d in dragons:
        chan = d.get('chan')
        code_str = f"({d['stock_code']})" if d['stock_code'] else ""
        if chan:
            pos = chan['position']
            sig = chan['signal']
            print(f"  {d['sector']} → {d['stock_name']}{code_str}  现价:{chan['current']:.2f}")
            print(f"    信号: {sig}  位置:{pos:.0f}%  量比:{chan['vol_ratio']:.1f}")
            if chan['stop_loss'] > 0:
                print(f"    止损:{chan['stop_loss']:.2f}  目标:{chan['target']:.2f}")
            if sig not in ("观望", "高位(注意风险)", "顶背离(可能见顶)"):
                has_signal = True
        else:
            print(f"  {d['sector']} → {d['stock_name']}{code_str}  K线数据不足")

    # 5. 风险预警
    print("\n⚠️ 风险预警")
    print("─" * 40)
    risks = []
    for s in sectors:
        flow_yi = s['flow'] / 10000
        if s['chg'] > 5 and flow_yi < 0:
            risks.append(f"  {s['name']} 涨{s['chg']:.1f}%但资金净流出{flow_yi:.1f}亿 → 冲高回落陷阱")
        if s['chg'] > 15:
            risks.append(f"  {s['name']} 涨{s['chg']:.1f}% → 涨幅过大，追高风险")

    if risks:
        for r in risks[:5]:
            print(r)
    else:
        print("  无明显异常")

    # 6. 持仓监控
    holdings = load_holdings()
    if holdings:
        print("\n👁️ 持仓监控")
        print("─" * 40)
        alerts = check_holdings(holdings)
        for a in alerts:
            icon = "🔴" if a['triggered'] == "STOP_LOSS" else "🟢" if a['triggered'] == "TARGET" else "⚪"
            print(f"  {icon} {a['name']}({a['code']}) 现价:{a['price']:.2f} 成本:{a['cost']:.2f} 盈亏:{a['chg_from_cost']:+.1f}%")
            if a['triggered'] == "STOP_LOSS":
                print(f"    ⚠️ 触发止损！止损价:{a['stop_loss']:.2f} → 必须卖出，不扛单！")
            elif a['triggered'] == "TARGET":
                print(f"    🎯 触发目标价！目标:{a['target']:.2f} → 考虑分批止盈")
            else:
                sl_str = f"{a['stop_loss']:.2f}" if a['stop_loss'] > 0 else "未设"
                tp_str = f"{a['target']:.2f}" if a['target'] > 0 else "未设"
                print(f"    止损:{sl_str}  目标:{tp_str}")

    # 7. 明日关注
    print("\n📌 明日关注")
    print("─" * 40)
    if market_status == "弱势" and not mainlines:
        print("  市场弱势且无明显主线，明日建议空仓观望")
    elif mainlines:
        buy_signals = [d for d in dragons if d.get('chan') and d['chan']['signal'] not in ("观望", "高位(注意风险)", "顶背离(可能见顶)")]
        if buy_signals:
            print("  有买点信号的龙头：")
            for d in buy_signals[:3]:
                chan = d['chan']
                code_str = f"({d['stock_code']})" if d['stock_code'] else ""
                print(f"  → {d['stock_name']}{code_str}  信号:{chan['signal']}")
                print(f"    入场: {chan['ma5']:.2f}~{chan['ma10']:.2f} (5~10日线)")
                print(f"    止损: {chan['stop_loss']:.2f}  目标: {chan['target']:.2f}")
        else:
            print("  关注主线龙头，等回踩均线再买：")
            for ml in mainlines[:3]:
                flow_yi = ml['flow'] / 10000
                code_str = f"({ml.get('lead_code','')})" if ml.get('lead_code') else ""
                print(f"  → {ml['lead_stock']}{code_str}  {ml['name']}板块  净流入:{flow_yi:+.1f}亿")
                print(f"    操作: 等回踩5日线附近介入，止损设前低下方3%")
    else:
        print("  无明确方向，小仓位试错")

    # 8. 交易纪律提醒
    print("\n💡 交易纪律")
    print("─" * 40)
    print("  · 买入前必须设好止损价，写在纸上")
    print("  · 到止损价无条件走人，不扛单")
    print("  · 到目标价分批止盈，不贪")
    print("  · 不追涨停板，等回踩再买")

    if is_friday:
        print("\n📌 周末提醒：持仓过周末需注意消息面风险")

    print("\n" + "=" * 60)
    print(f"⏰ 生成时间: {now.strftime('%Y-%m-%d %H:%M')}")
    print("⚠️ 以上分析仅供参考，不构成投资建议。")
    print("=" * 60)


if __name__ == "__main__":
    generate_report()
