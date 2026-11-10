#!/usr/bin/env python3
"""盘前事实采集 —— 供 08:25 早报素材脚本拼接为「区块0」。

抄 vibe-stock `orchestrator/src/finance/shortline/premarket.ts` 的取舍：
只输出**客观事实**（公告标题、停复牌名单、新股日历），不做任何好坏判断、
不给参与倾向、不排序打分。缺数据如实说「没取到」，绝不静默留白。

数据源：eltdx（通达信 7709），与 TSP 其它采集脚本口径一致。
  - f10.announcements(code)        个股公告
  - helpers.latest_suspended()     停复牌名单
  - helpers.ipo_calendar()         新股日历

用法：
  python scripts/ops/premarket_facts.py                  # 输出到 stdout
  python scripts/ops/premarket_facts.py --date 2026-11-04
  python scripts/ops/premarket_facts.py > facts.md
"""
from __future__ import annotations

import argparse
import contextlib
import sys
from datetime import date, datetime, timedelta

# 风险类字眼：公告标题命中就置顶。只做归类，不代表好坏（与 vibe-stock 同一口径）
RISK_WORDS = [
    "停牌", "复牌", "核查", "严重异常", "异常波动", "风险提示", "减持", "问询",
    "关注函", "监管", "立案", "处罚", "退市", "澄清", "终止",
]

MAX_WATCH = 8          # 只查板数最高的 N 只，控制请求量
ANN_PER_STOCK = 3      # 每只股票最多列几条公告
MAX_STOPPED = 20       # 停复牌最多列几条
MAX_IPO = 15           # 新股最多列几条


def _partition_files(day_dir):
    """单日分区内的数据文件（兼容 part.parquet 与上游流式落盘的 part-stream-*.parquet）。

    只认 part.parquet 会把「当天只同步了一次」的交易日当成无数据, 盘前事实因此
    静默少一天 (2026-11-09 实测就是这个原因)。
    """
    from pathlib import Path

    if not Path(day_dir).is_dir():
        return []
    return sorted(p for p in Path(day_dir).glob("part*.parquet") if p.is_file())


def _suspended_by_gap(data_dir, today: date) -> list[tuple[str, str, int]] | None:
    """本地日K口径的停牌名单：上一交易日有行情、今日无行情。

    返回 [(symbol, name, 连续无行情交易日数)]，按无行情天数降序。缺分区返回 None
    （表示「无法确认」，与「确认没有」区分开）。停牌一天和连续停牌十天对盘前的
    意义完全不同，所以把 gap 一并给出。
    """
    try:
        import polars as pl
    except ImportError:
        return None
    from pathlib import Path

    base = Path(data_dir) / "kline_daily"
    if not base.exists():
        return None
    parts = sorted(p for p in base.glob("date=*") if _partition_files(p))
    if len(parts) < 2:
        return None
    today_s = today.isoformat()
    # 取最近若干个分区（含今日），足够算 gap；没有今日分区说明盘前还没落盘
    recent = parts[-30:]
    dates = [p.name.replace("date=", "") for p in recent]
    if today_s not in dates:
        # 今日还没有日K落盘（早报在 08:25 生成时属于正常情况）—— 用「昨日 vs 前日」
        # 无法代替今日，此时按「无今日数据」如实返回 None
        return None

    idx = dates.index(today_s)
    pairs = [(dates[i], recent[i]) for i in range(max(0, idx - 20), idx + 1)]
    present: dict[str, set[str]] = {}
    for d, p in pairs:
        try:
            present[d] = set(pl.read_parquet(p, columns=["symbol"])["symbol"].to_list())
        except Exception:  # noqa: BLE001
            return None
    today_syms = present[today_s]

    names = _instrument_names(data_dir)
    out: list[tuple[str, str, int]] = []
    prev_union = set().union(*(present[d] for d, _ in pairs[:-1]))
    for sym in prev_union - today_syms:
        gap = 0
        for d, _ in reversed(pairs[:-1]):
            if sym in present[d]:
                break
            gap += 1
        out.append((sym, names.get(sym, "?"), gap + 1))
    out.sort(key=lambda x: -x[2])
    return out


def _instrument_names(data_dir) -> dict[str, str]:
    """symbol -> name，读 instruments 维表；取不到就返回空表（不影响主流程）。"""
    try:
        import polars as pl
    except ImportError:
        return {}
    from pathlib import Path

    p = Path(data_dir) / "instruments" / "instruments.parquet"
    if not p.exists():
        return {}
    try:
        df = pl.read_parquet(p, columns=["symbol", "name"])
        return dict(zip(df["symbol"].to_list(), df["name"].to_list(), strict=True))
    except Exception:  # noqa: BLE001
        return {}


def _http_text(url: str, *, encoding: str = "utf-8", referer: str = "") -> str | None:
    """取文本，失败返回 None（盘前事实宁可少一段，也不能整个脚本崩掉）。"""
    import urllib.request

    hdr = {"User-Agent": "Mozilla/5.0"}
    if referer:
        hdr["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=hdr)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read().decode(encoding, errors="replace")
    except Exception:  # noqa: BLE001
        return None


# 腾讯美股指数代码 **区分大小写**：`usDJI` 有数据，`usdji` 返回空壳不报错。
_US_INDEX = [("usDJI", "道琼斯"), ("usIXIC", "纳斯达克"), ("usINX", "标普500")]

# ---- 腾讯 gtimg 字段位（0-based，按 `~` 分隔）----
#
# 口径来源：vibe-stock `.agents/skills/data-access/scripts/sources/tencent.py:88-90`
# 的行情映射表（A 股/美股/港股共用同一套下标），不是本脚本临时试出来的：
#
#   q = {"name": vals[1], "price": vals[3], "last_close": vals[4], "open": vals[5],
#        "change_amt": vals[31], "change_pct": vals[32], "high": vals[33], "low": vals[34],
#        "limit_up": vals[47], "limit_down": vals[48], "vol_ratio": vals[49],
#        "pe_static": vals[52], "quote_time": vals[30]}
#
# 🔴 注意 vals[4] 是昨收、vals[5] 是今开 —— 曾把 vals[5] 当昨收，反算出的涨跌幅
#    与源报值对不上（-0.28% vs -0.38%），这类错误不报错、只静默给错数。
# 校验方式：每个字段都要能用 (price - last_close) / last_close 反算出 change_pct。
_GT_PRICE = 3
_GT_LAST_CLOSE = 4
_GT_QUOTE_TIME = 30
_GT_CHANGE_PCT = 32

# 外汇报价 `whUSDCNY` 的下标与上面不同，且腾讯自己只保证 3/5/21 三个位：
#   vibe-stock `.agents/skills/data-access/scripts/sources/global_research.py:198-215`
#   `rate = v[3]`（1 单位 base 兑多少 quote）、`time = v[5]`（YYYYMMDDHHMMSS 北京时间）、
#   `date = v[21]`。
# 昨收与涨跌幅 vibe 没有定义 → 本脚本不采信这两个下标，改为用 `rate / (1 + pct)`
# 反推昨收，pct 只用于交叉校验；两者对不上就放弃涨跌幅只报汇率本身。
_GT_FX_RATE = 3
_GT_FX_TIME = 5
_GT_FX_DATE = 21


def _f(v: str) -> float | None:
    """位取不到 / 空 / 非数 → None。绝不把缺失读成 0（0 会被当成一条有效读数）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if x != x else x


def _get(f: list[str], i: int) -> str:
    return f[i].strip() if len(f) > i else ""


def _overnight_us_fx() -> tuple[list[str], list[str]]:
    """隔夜外盘（美股三大指数 + 美元兑人民币），返回 (正常行, 没取到的项)。

    源：腾讯 gtimg（TSP 已有的数据源，ETF 实时价就走它）。字段位见上方常量表。
    涨跌幅不直接读源里的 change_pct，而是用 price/last_close 自己算并用源值校验
    —— 源下标一旦漂移，自己算的这一份还能发现不一致。
    """
    codes = ",".join([c for c, _ in _US_INDEX] + ["whUSDCNY"])
    text = _http_text(f"https://qt.gtimg.cn/q={codes}", encoding="gbk",
                     referer="https://gu.qq.com/")
    if not text:
        return [], ["腾讯行情接口不通"]

    rows: dict[str, list[str]] = {}
    for line in text.splitlines():
        if '="' not in line:
            continue
        key, _, rest = line.partition('="')
        rows[key.replace("v_", "").strip()] = rest.rstrip('";').split("~")

    ok: list[str] = []
    missing: list[str] = []
    for code, label in _US_INDEX:
        f = rows.get(code)
        if not f or len(f) <= _GT_CHANGE_PCT:
            missing.append(label)
            continue
        last, prev = _f(_get(f, _GT_PRICE)), _f(_get(f, _GT_LAST_CLOSE))
        src_pct = _f(_get(f, _GT_CHANGE_PCT))
        if last is None or not prev:
            missing.append(label)
            continue
        pct = (last - prev) / prev * 100
        # 只写报价日期，不换算时区（凌晨取到的仍是上一交易日的收盘）
        ts = _get(f, _GT_QUOTE_TIME)
        day = ts.split(" ")[0] if ts else "?"
        line = f"{label} {last:,.2f} ({pct:+.2f}%) [{day}]"
        # 自算与源报差超过 0.05 个百分点 → 下标口径变了，如实标出来而不是硬报一个数
        if src_pct is not None and abs(pct - src_pct) > 0.05:
            line += f" ⚠源报{src_pct:+.2f}%与反算不符"
        ok.append(line)

    f = rows.get("whUSDCNY")
    rate = _f(_get(f, _GT_FX_RATE)) if f else None
    if rate is None or rate <= 0:
        missing.append("美元兑人民币")
    else:
        day = _get(f, _GT_FX_DATE)
        stamp = _get(f, _GT_FX_TIME)
        # 腾讯自带的时间戳是 YYYYMMDDHHMMSS（北京时间），日期位偶尔为空时用它兜底
        if not day and len(stamp) >= 8:
            day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
        ok.append(f"美元兑人民币 {rate:.4f}" + (f" [{day}]" if day else ""))
    return ok, missing


def _overnight_a50() -> tuple[str | None, str | None]:
    """富时中国 A50 期指（新浪 hf_CHA50CFD），返回 (正常行, 没取到的原因)。

    A50 是夜盘/盘前看 A 股外资情绪最直接的连续合约报价。字段按 `,` 分隔：
      [0]=最新 [4]=高 [5]=低 [6]=时间 [7]=昨结算 [12]=日期 [13]=名称
    涨跌幅按「(最新-昨结算)/昨结算」算 —— 期货用结算价而不是昨收。
    """
    text = _http_text("https://hq.sinajs.cn/list=hf_CHA50CFD", encoding="gbk",
                      referer="https://finance.sina.com.cn")
    if not text or '="' not in text:
        return None, "新浪期指接口不通"
    payload = text.split('="', 1)[1].rstrip().rstrip('";')
    f = payload.split(",")
    if len(f) < 13:
        return None, "字段数不对"
    last, pre_settle = _f(f[0]), _f(f[7])
    if last is None:
        return None, "最新价为空"
    day, clock = f[12].strip(), f[6].strip()
    if pre_settle:
        pct = (last - pre_settle) / pre_settle * 100
        return f"A50 期指 {last:,.2f} ({pct:+.2f}%) [{day} {clock}]", None
    return f"A50 期指 {last:,.2f}（昨结算没取到，无涨跌幅） [{day} {clock}]", None


def _risk_word(title: str) -> str | None:
    for w in RISK_WORDS:
        if w in title:
            return w
    return None


def _recent_limit_stocks(data_dir, lookback_days: int = 12) -> list[tuple[str, str, int]]:
    """近 N 日出现过的涨停股，(code, name, 最高连板数)，按板数降序。

    读 TSP 自己的 ext_limit_board 明细表，不额外请求网络。
    """
    try:
        import polars as pl
    except ImportError:
        return []
    from pathlib import Path

    base = Path(data_dir) / "ext_data" / "ext_limit_board" / "timeseries"
    if not base.exists():
        return []
    parts = sorted((p for p in base.glob("date=*") if _partition_files(p)), reverse=True)
    if not parts:
        return []
    cutoff = date.today() - timedelta(days=lookback_days)
    frames = []
    for p in parts:
        try:
            d = date.fromisoformat(p.name.replace("date=", ""))
        except ValueError:
            continue
        if d < cutoff:
            break
        try:
            frames.append(pl.read_parquet(_partition_files(p)))
        except Exception:  # noqa: BLE001
            continue
    if not frames:
        return []
    df = pl.concat(frames, how="diagonal_relaxed")
    if "limit_type" not in df.columns:
        return []
    df = df.filter(pl.col("limit_type") == "limit_up")
    if df.is_empty():
        return []
    lvl = pl.col("board_level").fill_null(1) if "board_level" in df.columns else pl.lit(1)
    agg = (
        df.with_columns(lvl.cast(pl.Int64, strict=False).alias("_lvl"))
        .group_by([pl.col("code"), pl.col("name")])
        .agg(pl.col("_lvl").max().alias("boards"))
        .sort("boards", descending=True)
        .head(MAX_WATCH)
    )
    return [(r["code"], r["name"], int(r["boards"] or 1)) for r in agg.iter_rows(named=True)]


def build(client, data_dir, today: date) -> str:
    lines: list[str] = []
    add = lines.append

    add(f"## 区块0：盘前事实（隔夜外盘 / 公告 / 停复牌 / 新股 · {today.isoformat()}）")
    add("")
    add("> 只列客观事实。方括号里的是标题中命中的字眼，不代表好坏；本区块不做排序、评分或倾向判断。")
    add("")

    # ---- 0. 隔夜外盘 ----
    # 放在最前: 盘前最先看的是"昨晚外面发生了什么"。缺数据的逐个点名写「没取到」,
    # 不静默留白 —— 留白会被读成「没有变化」。
    add("### 隔夜外盘")
    us_ok, us_missing = _overnight_us_fx()
    a50_line, a50_err = _overnight_a50()
    if us_ok:
        add("、".join(us_ok))
    if a50_line:
        add(a50_line)
    if us_missing:
        add(f"没取到：{'、'.join(us_missing)}")
    if a50_err:
        add(f"A50 期指没取到（{a50_err}）")
    if not us_ok and not a50_line:
        add("隔夜外盘整体没取到，今天开盘前的外部参考缺失。")
    add("")

    # ---- 1. 连板股名单 ----
    watch = _recent_limit_stocks(data_dir)
    if not watch:
        add("### 连板股")
        add("近 12 日涨停明细没读到（扩展表 ext_limit_board 为空或缺失），公告一栏跳过。")
        add("")
    else:
        names = "、".join(f"{n}({c}, {b}板)" for c, n, b in watch)
        add(f"### 连板股（近 12 日，板数最高 {len(watch)} 只）")
        add(names)
        add("")

    # ---- 2. 公告 ----
    add("### 风险类公告")
    if not watch:
        add("(连板股名单不可用，本轮未查公告)")
    else:
        found = 0
        missing: list[str] = []
        for code, name, _boards in watch:
            ths = ("sh" if code.startswith(("6", "9")) else "bj" if code.startswith(("4", "8")) else "sz") + code
            try:
                resp = client.f10.announcements(ths)
                rows = list(getattr(resp, "rows", []) or [])
            except Exception:  # noqa: BLE001
                missing.append(name)
                continue
            if not rows:
                missing.append(name)
                continue
            risky = [r for r in rows if _risk_word(str(r.get("title", "")))]
            picked = (risky or rows)[:ANN_PER_STOCK]
            for r in picked:
                title = str(r.get("title", "")).strip()
                hit = _risk_word(title)
                mark = f"[{hit}]" if hit else ""
                add(f"- {name}({code}) {r.get('issue_date', '?')} {mark}{title}")
                found += 1
        if missing:
            add(f"- 公告没取到：{'、'.join(missing[:8])}")
        if found == 0 and not missing:
            add("(连板股近 12 日内无公告)")

    # ---- 3. 停复牌 ----
    # eltdx 的 helpers.latest_suspended() 名不副实：它返回全市场代码表（2900+ 只，
    # 含正常交易的股票），拿它算停复牌会得出「几乎所有连板股都停牌」的荒谬结论。
    # 改用本地 kline_daily 反推：某标的上一交易日有行情、当日无行情，即当日无成交
    # （停牌或被交易所暂停）。该判据在 601326/688121/000972 等样本上验证准确。
    add("")
    add("### 停复牌")
    stopped = _suspended_by_gap(data_dir, today)
    if stopped is None:
        add("本地日K缺分区，停复牌无法确认（不代表没有）。")
    elif not stopped:
        add("昨日有行情的标的中，今天全都有行情 —— 本地日K口径下今日无停牌。")
    else:
        add(f"今日无行情的标的 {len(stopped)} 只（本地日K口径）：")
        for sym, name, gap in stopped[:MAX_STOPPED]:
            add(f"- {name}({sym}) 已 {gap} 个交易日无行情")
        if len(stopped) > MAX_STOPPED:
            add(f"- 另有 {len(stopped) - MAX_STOPPED} 只没列出")

    # ---- 4. 新股 ----
    add("")
    add("### 新股")
    try:
        cal = client.helpers.ipo_calendar()
        rows = list(getattr(cal, "rows", []) or [])
    except Exception as e:  # noqa: BLE001
        add(f"新股日历没取到（{type(e).__name__}），无法确认。")
    else:
        if not rows:
            add("新股日历返回空，**无法确认今天有没有新股**。")
        else:
            today_s = today.isoformat()
            apply_today = [r for r in rows if str(getattr(r, "apply_date", "")).startswith(today_s)]
            if apply_today:
                add("今天申购：" + "、".join(
                    f"{getattr(r, 'name', '?')}({getattr(r, 'code', '?')}, {getattr(r, 'issue_price', '?')} 元)"
                    for r in apply_today[:MAX_IPO]))
            else:
                add("今天没有新股申购。")
            add(f"日历内共 {len(rows)} 条待发记录。")

    add("")
    add(f"--- 盘前事实结束（生成于 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}）")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="盘前事实采集（公告/停复牌/新股）")
    ap.add_argument("--date", default="", help="交易日 YYYY-MM-DD，默认今天")
    ap.add_argument("--data-dir", default="", help="TSP data 目录，默认按脚本位置推断")
    args = ap.parse_args()

    from pathlib import Path

    data_dir = Path(args.data_dir) if args.data_dir else Path(__file__).resolve().parents[2] / "data"
    today = date.fromisoformat(args.date) if args.date else date.today()

    try:
        import eltdx
    except ImportError:
        print("(eltdx 未安装，盘前事实跳过)", file=sys.stderr)
        return 2

    try:
        client = eltdx.TdxClient()
    except Exception as e:  # noqa: BLE001
        print(f"(eltdx 连接失败: {type(e).__name__}: {e})")
        return 0

    try:
        print(build(client, data_dir, today))
    finally:
        with contextlib.suppress(Exception):
            client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
