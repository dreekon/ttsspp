#!/usr/bin/env python3
"""
新浪5分钟K线量价分析模块
拉上证指数 sh000001 今日5分钟K线，做量价形态描述
输出纯文本，供 preclose_decision.py 集成到14:45报告
"""
import json, sys, math
from datetime import datetime, date
from typing import Optional

from retry_utils import requests_get as _retry_get

SINA_5MIN_URL = (
    "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData"
)


def fetch_5min(code: str = "sh000001", datalen: int = 200) -> list[dict]:
    """拉取新浪5分钟K线，返回sorted list[{day, open, high, low, close, volume}]"""
    params = {"symbol": code, "scale": "5", "ma": "no", "datalen": str(datalen)}
    text = _retry_get(SINA_5MIN_URL, params=params, timeout=15, retries=3)
    if text is None:
        return []
    data = json.loads(text)
    if not data:
        return []
    # 排序（新浪返回顺序可能不稳定）
    data.sort(key=lambda x: x["day"])
    return data


def parse_value(v) -> float:
    return float(v) if v else 0.0


def parse_int(v) -> int:
    return int(v) if v else 0


def describe_volume_price(bars: list[dict], name: str = "上证指数 sh000001") -> str:
    """生成量价形态描述文本"""
    if not bars:
        return "暂无5分钟K线数据"

    today = date.today().isoformat()
    today_bars = [b for b in bars if b["day"].startswith(today)]
    if not today_bars:
        return "今日无交易数据"

    # 解析
    records = []
    for b in today_bars:
        records.append({
            "time": b["day"][11:16],
            "open": parse_value(b["open"]),
            "high": parse_value(b["high"]),
            "low": parse_value(b["low"]),
            "close": parse_value(b["close"]),
            "volume": parse_int(b["volume"]),
        })

    first = records[0]
    last = records[-1]

    # 自动判断价格层级：ETF(~1元) vs 指数(~1000点)
    max_price = max(max(r["high"], r["low"], r["close"]) for r in records)
    is_etf_level = max_price < 100  # ETF价格一般<100，指数一般>1000
    fmt = ".3f" if is_etf_level else ".0f"
    # ETF阈值：0.02元 ≈ 2%（对1元ETF），指数阈值：100点 ≈ 10%
    big_move_pts = 0.02 if is_etf_level else 100
    mid_move_pts = 0.01 if is_etf_level else 50

    # 全日高低点
    all_high = max(r["high"] for r in records)
    all_low = min(r["low"] for r in records)
    high_r = next(r for r in records if abs(r["high"] - all_high) < (0.001 if is_etf_level else 1.0))
    low_r = next(r for r in records if abs(r["low"] - all_low) < (0.001 if is_etf_level else 1.0))

    # 分阶段分析
    # 上午: 09:35-11:30
    am = [r for r in records if r["time"] <= "11:30"]
    # 下午: 13:00-15:00
    pm = [r for r in records if r["time"] >= "13:00"]

    # 计算各阶段涨跌幅
    am_open = am[0]["open"] if am else first["open"]
    am_close = am[-1]["close"] if am else last["close"]
    pm_open = pm[0]["open"] if pm else None
    pm_close = pm[-1]["close"] if pm else last["close"]

    # 尾盘最后1小时 (14:00-15:00)
    tail = [r for r in records if "14:" in r["time"] or "15:00" in r["time"]]

    # 成交量分析
    volumes = [r["volume"] for r in records]
    avg_vol = sum(volumes) / len(volumes) if volumes else 0
    max_vol = max(volumes) if volumes else 0
    max_vol_r = next(r for r in records if r["volume"] == max_vol)

    # 尾盘量价
    tail_vol = sum(r["volume"] for r in tail)
    tail_avg = tail_vol / len(tail) if tail else 0
    tail_vol_ratio = tail_avg / avg_vol if avg_vol > 0 else 1.0

    # K线形态检测
    def _candle_type(o, c, h, l):
        body = abs(c - o)
        upper = h - max(o, c)
        lower = min(o, c) - l
        total = body + upper + lower
        if total == 0:
            return "十字星"
        body_ratio = body / total
        if body_ratio < 0.1:
            return "十字星"
        if c > o:
            if upper > body * 2 and lower < body * 0.5:
                return "长上影阳线(冲高回落)"
            if lower > body * 2 and upper < body * 0.5:
                return "长下影阳线(探底回升)"
            return "阳线"
        else:
            if upper > body * 2 and lower < body * 0.5:
                return "长上影阴线(冲高回落)"
            if lower > body * 2 and upper < body * 0.5:
                return "长下影阴线(探底回升)"
            return "阴线"

    # 最后3根K线形态
    last3 = records[-3:]
    last3_shapes = [f"{r['time']} {_candle_type(r['open'], r['close'], r['high'], r['low'])}" for r in last3]

    # 连续涨跌检测
    def _consecutive(rs, key="close"):
        if len(rs) < 3:
            return "-"
        ups = 0
        downs = 0
        for i in range(1, len(rs)):
            if rs[i][key] > rs[i - 1][key]:
                ups += 1
                downs = 0
            elif rs[i][key] < rs[i - 1][key]:
                downs += 1
                ups = 0
        if ups >= 3:
            return f"连涨{ups}根"
        if downs >= 3:
            return f"连跌{downs}根"
        return "-"

    tail_trend = _consecutive(tail)

    # 构建输出
    lines = []
    lines.append(f"📈 {name} · 5分钟量价形态")
    lines.append(f"   {today}")
    lines.append("")

    # 全景
    chg = (last["close"] - first["open"]) / first["open"] * 100
    lines.append(f"  【全景】{first['time']}开{first['open']:{fmt}} → {last['time']}收{last['close']:{fmt}}")
    lines.append(f"  全日波幅 {all_high-all_low:{fmt}}点 ({all_high:{fmt}}~{all_low:{fmt}})")
    lines.append(f"  涨跌幅 {chg:+.2f}%")

    # 分阶段
    am_chg = (am_close - am_open) / am_open * 100
    lines.append(f"\n  【上午】{am[0]['time']}→{am[-1]['time']} {am_chg:+.2f}%")
    if pm_open:
        pm_chg = (pm_close - pm_open) / pm_open * 100
        lines.append(f"  【下午】{pm[0]['time']}→{pm[-1]['time']} {pm_chg:+.2f}%")

    # 关键时间点
    lines.append(f"  【日高】{high_r['time']} @ {all_high:{fmt}}")
    lines.append(f"  【日低】{low_r['time']} @ {all_low:{fmt}}")

    # 成交量
    lines.append(f"\n  【成交量】平均 {avg_vol/1e8:.2f}亿/根  最大 {max_vol_r['time']} @ {max_vol/1e8:.2f}亿")
    lines.append(f"  尾盘量比 {tail_vol_ratio:.2f}x (尾盘{len(tail)}根均值 vs 全天)")

    # 尾盘形态
    lines.append(f"\n  【尾盘形态】{tail_trend}")
    for s in last3_shapes:
        lines.append(f"    {s}")

    # 趋势判断
    lines.append(f"\n  【趋势判断】")
    # 下午高低点
    pm_high = max(r["high"] for r in pm)
    pm_low = min(r["low"] for r in pm)
    # 尾盘最后30分钟
    last30 = [r for r in records if r["time"] >= "14:30"]
    if last30:
        l30_open = last30[0]["close"]
        l30_close = last30[-1]["close"]
        l30_chg = (l30_close - l30_open) / l30_open * 100
        if l30_chg > 0.3:
            lines.append(f"  ✅ 尾盘30分钟拉升 {l30_chg:+.2f}%，买盘增强")
        elif l30_chg > 0:
            lines.append(f"  👀 尾盘30分钟微涨 {l30_chg:+.2f}%，偏稳")
        elif l30_chg > -0.3:
            lines.append(f"  ⚠️ 尾盘30分钟微跌 {l30_chg:+.2f}%，偏弱")
        else:
            lines.append(f"  🔴 尾盘30分钟下跌 {l30_chg:+.2f}%，抛压较大")

    # 下午整体趋势
    if pm_high - pm_low > big_move_pts:
        if big_move_pts == 100:
            lines.append(f"  下午波幅{pm_high-pm_low:.0f}点超大，多空分歧剧烈")
        else:
            lines.append(f"  下午波幅{pm_high-pm_low:.3f}超大，多空分歧剧烈")
    elif pm_high - pm_low > mid_move_pts:
        if mid_move_pts == 50:
            lines.append(f"  下午波幅{pm_high-pm_low:.0f}点偏大，存在博弈")
        else:
            lines.append(f"  下午波幅{pm_high-pm_low:.3f}偏大，存在博弈")

    # 量价背离检测
    if tail_vol_ratio > 1.5:
        lines.append(f"  尾盘放量(量比{tail_vol_ratio:.2f})，关注方向选择")
    elif tail_vol_ratio < 0.6:
        lines.append(f"  尾盘缩量(量比{tail_vol_ratio:.2f})，动能不足")

    return "\n".join(lines)


CODE_NAME_MAP = {
    "sh000001": "上证指数 sh000001",
    "sh000016": "上证50 sh000016",
    "sh000300": "沪深300 sh000300",
    "sh000688": "科创50 sh000688",
    "sz399001": "深证成指 sz399001",
    "sz399006": "创业板指 sz399006",
    "sz399852": "中证创新药产业指数 sz399852",
    "sh000933": "中证创新药产业指数 sh000933",
    "sh000852": "中证1000 sh000852",
    "sh000905": "中证500 sh000905",
}


def main():
    argc = len(sys.argv)
    code = sys.argv[1] if argc > 1 else "sh000001"
    if argc > 2:
        name = sys.argv[2]
    else:
        name = CODE_NAME_MAP.get(code, f"指数 {code}")
    bars = fetch_5min(code)
    print(describe_volume_price(bars, name))


if __name__ == "__main__":
    main()
