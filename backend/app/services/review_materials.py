"""AI 复盘的素材装配: 新闻分层 / 持仓与自选 / S10 / 个股策略扩展槽。

为什么单独成文件 (2026-11-23):
    复盘报告此前只有"盘面数字 + 一句降级的新闻说明"。用户要的是
    「大盘新闻 / 自选所属板块新闻 / 持仓个股新闻 / S10 / 持仓与自选」这些
    能对上他自己的仓位的信息。这些东西各有各的数据源和"数据日期",
    混在 market_recap.py 里会让 prompt 构建与取数纠缠, 故剥离到本模块。

时间可溯源是本模块的第一原则:
    每个 block 返回的文本**必须**自带数据日期; 取不到当日数据时
    **绝不拿别的日期冒充**, 而是显式写"最新是 X, 非基准日"。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# 每层新闻最多取几条 / 全文总字数上限 (prompt 预算, 超了会稀释盘面数据)
NEWS_PER_LAYER = 3
NEWS_TOTAL_CHARS = 1200

_NEWS_ROOT = ("ext_data", "news_feed", "timeseries")


# ================================================================
# 通用: 分区读取
# ================================================================

def _partition_files(base: Path, as_of: date) -> list[Path]:
    """`<base>/date=YYYY-MM-DD/part*.parquet`; 注意 kline 表路径没有 timeseries 中间层,
    ext 表才有 (`ext_data/<id>/timeseries/date=*/`)。"""
    d = base / f"date={as_of.isoformat()}"
    return sorted(d.glob("part*.parquet")) if d.is_dir() else []


def read_table_all(table: str, data_dir: Path, as_of: date,
                   columns: list[str] | None = None) -> dict[str, dict]:
    """读 `data/<table>/date=YYYY-MM-DD/part*.parquet` → {symbol: row}。

    直接读分区而不是走 `read_table()` 的 registry 列校验: registry 声明的列与
    实际 parquet 未必一致 (曾经向 kline_daily_enriched 索要它根本没有的
    `change_pct` 列, 异常被吞导致收盘价全空)。读不到就返回空, 由调用方
    显式降级, 不猜。
    """
    import polars as pl

    files = _partition_files(data_dir / table, as_of)
    if not files:
        return {}
    try:
        df = pl.read_parquet(files)
    except Exception as e:  # noqa: BLE001
        logger.warning("读取分区失败 %s %s: %s", table, as_of, e)
        return {}
    if df.is_empty() or "symbol" not in df.columns:
        return {}
    keep = [c for c in (columns or df.columns) if c in df.columns]
    if "symbol" not in keep:
        keep = ["symbol"]
    out: dict[str, dict] = {}
    for r in df.select(keep).to_dicts():
        sym = str(r.get("symbol") or "")
        if sym:
            out[sym] = r
    return out


def _latest_partition_date(base: Path, as_of: date | None = None) -> date | None:
    best: date | None = None
    if not base.is_dir():
        return None
    for p in base.glob("date=*"):
        try:
            d = date.fromisoformat(p.name.split("=", 1)[1])
        except (IndexError, ValueError):
            continue
        if as_of is not None and d > as_of:
            continue
        if best is None or d > best:
            best = d
    return best


# ================================================================
# 1. 新闻分层
# ================================================================

def _sector_keywords(text: str, short_ok: bool = False) -> list[str]:
    """把 `电子化学品` / `光伏设备-光伏电池组件` 这种行业串拆成可用于匹配的词。

    只认「精简后的二级名」(`电子化学品` / `军工` / `光伏`): 一级名(`元件`、`电力设备`)
    泛到会把"摩根大通电子欺诈"这类无关新闻塞进自选层。宁可漏, 不可错。

    short_ok=True 时额外放行 2 字前缀(`军工电子`→`军工`、`光伏设备`→`光伏`):
    同花顺二级行业常是复合词, 只做全文匹配会漏掉主力新闻; 但这层更泛, 只用于
    自选/持仓层, 不进 sectors 层。
    """
    if not text:
        return []
    parts = [q.strip() for q in str(text).replace("/", "-").split("-") if q.strip()]
    if not parts:
        return []
    names = list(reversed(parts))        # 二级名更具体, 优先
    for q in list(names):
        for _ in ("Ⅲ", "Ⅱ", "III"):
            if q.endswith(_):
                names.append(q[: -len(_)])
    words = [w.strip() for w in names if 2 <= len(w.strip()) <= 6]
    if short_ok:
        for q in names:
            # 复合二级名取前 2 字(`军工电子`→`军工`、`光伏设备`→`光伏`); `电子化学品`→
            # `电子` 太泛(会命中"摩根大通电子欺诈"), 加「化学品/材料/化学」后缀的词不取前缀。
            if len(q) >= 4 and not q.endswith(("化学品", "材料", "化学", "制品")):
                words.append(q[:2])
    words.sort(key=len, reverse=True)    # 长词优先命中, 结果里的【】标记才具体
    seen: set[str] = set()
    uniq: list[str] = []
    for w in words:
        if w and w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq


def _news_partitions(data_dir: Path, as_of: date) -> tuple[list[Path], date | None, bool]:
    """返回 (分区文件, 实际日期, 是否 stale)。as_of 无分区时回退最近一个分区并标 stale。"""
    base = data_dir.joinpath(*_NEWS_ROOT)
    files = _partition_files(base, as_of)
    if files:
        return files, as_of, False
    latest = _latest_partition_date(base, as_of)
    if latest is None:
        return [], None, True
    return _partition_files(base, latest), latest, True


def _news_title(item: dict) -> str:
    return str(item.get("title") or item.get("feed_title") or "").strip()


def _news_line(item: dict) -> str:
    title = _news_title(item)
    summary = str(item.get("summary") or "").strip()
    if summary:
        summary = summary.replace("\n", " ")[:60]
        return f"- {title} | {summary}"
    return f"- {title}"


def _match_sector(item: dict, keywords: list[str]) -> str | None:
    hay = f"{_news_title(item)} {item.get('summary') or ''}"
    for kw in keywords:
        if kw and kw in hay:
            return kw
    return None


def load_news_by_layer(data_dir: Path, as_of: date,
                       watch_industries: list[str] | None = None,
                       holding_industries: list[str] | None = None) -> dict:
    """按四层取新闻: market(大盘) / sectors(自选板块) / watch(自选个股) / holdings(持仓个股)。

    Returns:
        {"latest": str|None, "stale": bool, "layers": {层: [条目...]}, "note": str}
        条目 = {"title", "layer", "hit"}。
    """
    import polars as pl

    files, actual, stale = _news_partitions(data_dir, as_of)
    out: dict = {"latest": actual.isoformat() if actual else None, "stale": stale,
                 "layers": {"market": [], "sectors": [], "watch": [], "holdings": []},
                 "note": ""}
    if stale:
        out["note"] = (f"新闻数据日期 {actual.isoformat() if actual else '缺失'}，"
                       f"非基准日 {as_of.isoformat()}（数据源断更）。")
    if not files:
        out["note"] = "新闻数据缺失。"
        return out

    try:
        df = pl.read_parquet(files)
    except Exception as e:  # noqa: BLE001
        logger.warning("新闻分区读取失败: %s", e)
        out["note"] = "新闻数据读取失败。"
        return out
    if df.is_empty():
        out["note"] = "新闻数据为空。"
        return out

    cols = [c for c in ("title", "feed_title", "summary", "published_at", "category") if c in df.columns]
    items = df.select(cols).to_dicts()

    sector_kw: list[str] = []
    hold_kw: list[str] = []
    for ind in holding_industries or []:
        hold_kw.extend(_sector_keywords(ind, short_ok=True))
        sector_kw.extend(_sector_keywords(ind))
    watch_kw: list[str] = []
    for ind in watch_industries or []:
        watch_kw.extend(_sector_keywords(ind, short_ok=True))
        sector_kw.extend(_sector_keywords(ind))

    # 分层去重: 一条新闻只进最具体的那一层 (holdings > watch > sectors > market)
    used: set[str] = set()

    def _take(layer: str, pred, limit: int = NEWS_PER_LAYER) -> list[dict]:
        got: list[dict] = []
        for it in items:
            title = _news_title(it)
            if not title or title in used:
                continue
            hit = pred(it)
            if not hit:
                continue
            used.add(title)
            got.append({"title": title, "layer": layer, "hit": hit, "_item": it})
            if len(got) >= limit:
                break
        # 命中词越具体(越长)越靠前, 让"元件板块拉升"排在泛词新闻之前
        got.sort(key=lambda r: -(len(str(r.get("hit") or "")) if r.get("hit") != "市场" else 0))
        return got

    out["layers"]["holdings"] = _take(
        "holdings", lambda it: _match_sector(it, hold_kw) if hold_kw else None)
    out["layers"]["watch"] = _take(
        "watch", lambda it: _match_sector(it, watch_kw) if watch_kw else None)
    out["layers"]["sectors"] = _take(
        "sectors", lambda it: _match_sector(it, sector_kw) if sector_kw else None)
    # 大盘层: 填满剩余预算, 优先宏观/政策类
    out["layers"]["market"] = _take("market", lambda it: "市场" if True else None)
    return out


def format_news_layers(layers: dict) -> str:
    """把四层素材拼成 prompt 段。空层不占位, 全空时给一句明确说明。"""
    names = {"market": "大盘要闻", "sectors": "自选板块要闻",
             "watch": "自选个股要闻", "holdings": "持仓个股要闻"}
    chunks: list[str] = []
    total = 0
    for key, label in names.items():
        rows = (layers.get("layers") or {}).get(key) or []
        if not rows:
            continue
        body: list[str] = []
        for r in rows:
            line = _news_line(r.get("_item") or r)
            if already := r.get("hit"):
                line = f"{line} 【{already}】"
            if total + len(line) > NEWS_TOTAL_CHARS:
                break
            total += len(line)
            body.append(line)
        if body:
            chunks.append(f"### {label}\n" + "\n".join(body))
        if total >= NEWS_TOTAL_CHARS:
            break
    note = str(layers.get("note") or "")
    if not chunks:
        return note or "（四层均无可用新闻）"
    return (note + "\n" if note else "") + "\n\n".join(chunks)


# ================================================================
# 2. 持仓与自选
# ================================================================

def _bare(symbol: str) -> str:
    return str(symbol).split(".")[0]


# 收盘价表: 股票与 ETF 分表存放, 少读一张就是「收盘 —」
_CLOSE_TABLES = ("kline_daily_enriched", "kline_etf_enriched")


def _close_map(repo, data_dir: Path, as_of: date) -> dict[str, dict]:
    """{symbol: {"close", "change_pct"}}。收盘读当日分区, 涨跌幅用前一交易日收盘现算。

    股票在 `kline_daily_enriched`, ETF/LOF 在 `kline_etf_enriched` —— 只看前者会让
    所有 ETF 持仓显示「收盘 —」(2026-11-23 实测 159558.SZ 踩中)。
    """
    rows: dict[str, dict] = {}
    for table in _CLOSE_TABLES:
        for sym, r in read_table_all(table, data_dir, as_of,
                                     columns=["symbol", "close", "quote_date"]).items():
            rows.setdefault(sym, r)
    out: dict[str, dict] = {}
    for sym, r in rows.items():
        close = r.get("close")
        try:
            close = float(close) if close is not None else None
        except (TypeError, ValueError):
            close = None
        out[sym] = {"close": close, "change_pct": None}
    if repo is not None:
        for sym, rec in out.items():
            if rec["close"] is None:
                continue
            try:
                prev = _prev_close(repo, sym, as_of)
            except Exception:  # noqa: BLE001
                prev = None
            if prev:
                rec["change_pct"] = rec["close"] / prev - 1
    return out


_ETF_PREFIX = ("15", "16", "50", "51", "52", "56", "58")


def _asset_type(symbol: str) -> str:
    """股票 / ETF 的二分判定 (维表是唯一真源, 这里只做 ETF 段前缀的保守近似)。"""
    return "etf" if _bare(symbol)[:2] in _ETF_PREFIX else "stock"


def _prev_close(repo, symbol: str, as_of: date) -> float | None:
    """as_of **之前** 的最近收盘价; 取不到返回 None (不猜、不拿当日顶替)。"""
    try:
        df = repo.get_daily_closes(_asset_type(symbol), symbol,
                                   as_of - timedelta(days=30), as_of)
    except Exception:  # noqa: BLE001
        return None
    if df is None or getattr(df, "is_empty", lambda: True)():
        return None
    rows = df.to_dicts() if hasattr(df, "to_dicts") else []
    prev = None
    for r in rows:
        d = r.get("date")
        d = d if isinstance(d, date) else date.fromisoformat(str(d)[:10]) if d else None
        c = r.get("close")
        if d is None or d >= as_of or c is None:
            continue
        prev = float(c)
    return prev


def _industry_map(data_dir: Path) -> dict[str, str]:
    """{symbol: 同花顺一级行业}。取 ext_hy_ths 的「所属同花顺行业」首段。"""
    import polars as pl

    p = data_dir / "ext_data" / "ext_hy_ths" / "part.parquet"
    if not p.exists():
        p = data_dir / "ext_data" / "ext_hy_ths" / "timeseries" / "part.parquet"
    if not p.exists():
        return {}
    try:
        df = pl.read_parquet(p)
    except Exception as e:  # noqa: BLE001
        logger.warning("行业表读取失败: %s", e)
        return {}
    sym_col = "symbol" if "symbol" in df.columns else ("股票代码" if "股票代码" in df.columns else None)
    ind_col = "所属同花顺行业" if "所属同花顺行业" in df.columns else None
    if not sym_col or not ind_col:
        return {}
    out: dict[str, str] = {}
    for r in df.select([sym_col, ind_col]).to_dicts():
        sym, ind = str(r.get(sym_col) or ""), str(r.get(ind_col) or "")
        if not sym or not ind:
            continue
        out[sym] = ind.split("-")[0]
    return out


def _watchlist(data_dir: Path) -> list[str]:
    import polars as pl

    p = data_dir / "user_data" / "watchlist.parquet"
    if not p.exists():
        return []
    try:
        df = pl.read_parquet(p)
    except Exception as e:  # noqa: BLE001
        logger.warning("自选表读取失败: %s", e)
        return []
    cols = [c for c in ("symbol",) if c in df.columns]
    if not cols:
        return []
    return [str(r["symbol"]) for r in df.select(cols).to_dicts() if r.get("symbol")]


def _lots(data_dir: Path) -> list[dict]:
    import json as _json

    try:
        from app.strategy import lots as lots_mod
        return list(lots_mod.load_all(data_dir) or [])
    except Exception:  # noqa: BLE001
        pass
    root = data_dir / "user_data" / "lots"
    if not root.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(root.glob("*.json")):
        try:
            out.append(_json.loads(f.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


def _lot_thresholds(lot: dict) -> tuple[float | None, float | None]:
    """从 lot 派生 (止盈价, 止损价)。"""
    try:
        from app.strategy import lots as lots_mod
        prule, _ = lots_mod.lot_to_rules(lot)
    except Exception:  # noqa: BLE001
        prule = None
    target = stop = None
    cost = lot.get("cost_price")
    try:
        cost = float(cost) if cost is not None else None
    except (TypeError, ValueError):
        cost = None
    if not prule or cost is None:
        return None, None
    for c in (prule.get("conditions") or []):
        try:
            op, val = c.get("op"), float(c.get("value"))
        except (TypeError, ValueError):
            continue
        if op in (">=", ">"):
            target = val
        elif op in ("<=", "<"):
            stop = val
    return target, stop


def _price_hit(conditions: list[dict], close: float | None) -> bool | None:
    """只看 price 类条件; 收盘价缺失时返回 None (未知), 不冒充"未触及"。"""
    if close is None:
        return None
    hit: bool | None = None
    for c in conditions or []:
        field = str(c.get("field") or "")
        if field not in ("close", "price", "last"):
            continue
        try:
            val = float(c.get("value"))
        except (TypeError, ValueError):
            continue
        op = c.get("op")
        r = (close >= val) if op in (">=", ">") else (close <= val) if op in ("<=", "<") else None
        if r is None:
            continue
        hit = bool(r) if hit is None else (hit or bool(r))
    return hit


def build_holdings_block(data_dir: Path, as_of: date, repo=None) -> tuple[str, str | None, bool]:
    """持仓 + 自选段落。

    Returns:
        (文本, 行情日期, 是否 stale)
    """
    closes = _close_map(repo, data_dir, as_of)
    ind_by_sym = _industry_map(data_dir)
    if not closes:
        return "（当日行情数据缺失，无法给出持仓与自选的价格与涨跌）", None, True
    quote_date = as_of.isoformat()

    name_by_sym: dict[str, str] = {}
    if repo is not None:
        try:
            name_by_sym = repo.get_name_map(list(closes.keys())) or {}
        except Exception:  # noqa: BLE001
            name_by_sym = {}

    watch = _watchlist(data_dir)
    hold_lots = _lots(data_dir)

    lines: list[str] = []

    def _one(sym: str, label: str, cost: float | None = None,
             target: float | None = None, stop: float | None = None,
             rules: list[dict] | None = None) -> str:
        rec = closes.get(sym) or {}
        close = rec.get("close")
        chg = rec.get("change_pct")
        industry = ind_by_sym.get(sym)
        if not industry:
            industry = "无行业分类 (ETF/LOF)" if _bare(sym)[:2] in (
                "15", "16", "50", "51", "52", "56", "58") else "无行业分类"
        bits = [f"{label} {name_by_sym.get(sym) or _bare(sym)}({sym})",
                f"行业: {industry}",
                f"收盘 {close:.3f}" if close is not None else "收盘 —",
                f"涨跌 {chg * 100:+.2f}%" if chg is not None else "涨跌 —"]
        if cost:
            bits.append(f"成本 {cost:g}")
            if close is not None:
                bits.append(f"偏离成本 {(close / cost - 1) * 100:+.2f}%")
        if target:
            bits.append(f"止盈阈值 {target:g}")
        if stop:
            bits.append(f"止损阈值 {stop:g}")
        price_rules = [r for r in (rules or []) if r.get("type") == "price"]
        if price_rules:
            hit = _price_hit([c for r in price_rules for c in (r.get("conditions") or [])], close)
            if hit is None:
                bits.append(f"价格规则 {len(price_rules)} 条(收盘价缺失, 无法判断)")
            else:
                bits.append(f"价格规则 {len(price_rules)} 条" + ("(已触及)" if hit else "(未触及)"))
        elif rules:
            bits.append(f"监控规则 {len(rules)} 条(非价格条件)")
        return "- " + " · ".join(bits)

    trades_latest = _latest_trade_date(data_dir)
    if trades_latest:
        lines.append(f"(交易流水最新 {trades_latest}，以下不含 {as_of.isoformat()} 当日盈亏)")

    for lot in hold_lots:
        sym = str(lot.get("symbol") or "").strip()
        if not sym:
            continue
        target, stop = _lot_thresholds(lot)
        try:
            cost = float(lot.get("cost_price")) if lot.get("cost_price") is not None else None
        except (TypeError, ValueError):
            cost = None
        rules: list[dict] = []
        try:
            from app.strategy import lots as lots_mod
            prule, drule = lots_mod.lot_to_rules(lot)
            rules = [r for r in (prule, drule) if r]
        except Exception:  # noqa: BLE001
            rules = []
        lines.append(_one(sym, "持仓", cost, target, stop, rules))

    for sym in watch:
        if any(str(l.get("symbol")) == sym for l in hold_lots):
            continue
        lines.append(_one(sym, "自选"))

    if not lines:
        return "（空仓且无自选）", quote_date, False
    return "\n".join(lines), quote_date, False


def _latest_trade_date(data_dir: Path) -> str | None:
    import polars as pl

    p = data_dir / "user_trades" / "part.parquet"
    if not p.exists():
        return None
    try:
        df = pl.read_parquet(p)
    except Exception:  # noqa: BLE001
        return None
    if df.is_empty():
        return None
    for col in ("date", "trade_date", "datetime", "time"):
        if col in df.columns:
            vals = df.select(pl.col(col).cast(pl.Utf8)).to_series().to_list()
            vals = [v for v in vals if v]
            if vals:
                return sorted(vals)[-1][:10]
    return None


# ================================================================
# 3. S10
# ================================================================

def build_s10_block(repo=None, as_of: date | None = None, data_dir: Path | None = None,
                    prices: dict[str, float | None] | None = None,
                    s10: dict | None = None) -> tuple[str, str | None]:
    """S10 溢价/动量段落。

    数据从 `s10` 的池快照来(即 `GET /api/s10/premium` 的返回体), 由调用方传入:
    服务层不得反向 import 到 API 层求值(守卫 tests/test_layering_no_service_to_api.py
    只禁新增倒挂), 与其为了拼一段文字去倒挂, 不如由 API 层把算好的快照递进来。

    prices 是**盘中现价**(6 位代码 → 价格): 不传会让 `s10_momentum.compute`
    拿昨收当现价算斜率, 盘中复盘会失真。策略参数一律取自
    `s10_momentum.strategy_params()`, 本模块不复制任何阈值。

    s10 为 None 时(定时复盘不经过 API 层)退化为"仅述事实": 报出行情不可用的原因,
    绝不凭猜测写涨幅或排名。
    """
    from app.services import s10_momentum

    params = s10_momentum.strategy_params()
    navs: dict[str, dict] = {}
    nav_date = None
    cfg_pool: list[str] = []
    if s10:
        navs = {str(it.get("symbol") or it.get("code") or ""): {
                    "nav": it.get("nav"), "date": it.get("nav_date")}
                for it in (s10.get("items") or [])}
        nav_date = s10.get("nav_date")
        cfg_pool = list((s10.get("momentum_pool") or {}).get("pool") or [])
    codes = sorted({str(i.get("symbol")) for i in (s10.get("items") if s10 else []) or []
                    if i.get("symbol")} | set(cfg_pool))

    mom: dict[str, dict] = {}
    try:
        mom = s10_momentum.compute(codes, dict(prices or {}), today=as_of, repo=repo)
    except Exception as e:  # noqa: BLE001
        logger.warning("S10 动量计算失败: %s", e)

    last_rank_path = data_dir / "user_data" / "s10_event_state.json" if data_dir else None
    prev_rank = _prev_ranks(last_rank_path)

    lines: list[str] = []
    if not s10:
        # 定时复盘链路上行情服务已就绪时才会有快照; 拿不到就不猜, 只述事实
        lines.append("(S10 行情快照不可用: 复盘链路未提供 quote_service, 无法重算当日溢价与斜率)")
    if not nav_date:
        nav_dates = {str(v.get("date")) for v in navs.values() if v.get("date")}
        nav_date = max(nav_dates) if nav_dates else None
    lines.append(
        f"(净值日期 {nav_date or '缺失'} · 斜率门槛 {params.get('slope_min')} · "
        f"取前 {params.get('top_n')} 名入池)")
    ranked = [c for c in codes if (mom.get(c) or {}).get("rank") is not None]
    ranked.sort(key=lambda c: (mom.get(c) or {}).get("rank") or 99)
    if not ranked:
        lines.append("- 本日无标的达到斜率门槛, 候选池为空")
    for code in ranked[: max(params.get("top_n") or 3, 3)]:
        rec = mom.get(code) or {}
        nav = (navs.get(code) or {})
        bits = [f"#{rec.get('rank')} {code}"]
        if nav.get("nav") is not None:
            bits.append(f"净值 {float(nav['nav']):.4f}")
        bits.append(f"斜率 {rec.get('slope')}")
        bits.append(f"ATR14 {rec.get('atr14')}")
        if rec.get("in_pool"):
            bits.append("已入池")
        pr = prev_rank.get(code)
        if pr is not None:
            bits.append(f"上日第 {pr} 名")
        if rec.get("kline_date"):
            bits.append(f"日K {rec['kline_date']}")
        lines.append("- " + " · ".join(bits))

    # 近一周事件
    try:
        from app.services import s10_events
        evts = s10_events.read_events() or []
        if evts:
            lines.append("近期信号:")
            for e in evts[-5:]:
                lines.append(f"- {e.get('date')} {e.get('code')} {e.get('kind') or e.get('type')}")
    except Exception as e:  # noqa: BLE001
        logger.debug("S10 事件读取失败: %s", e)

    return "\n".join(lines), nav_date


def _prev_ranks(path: Path | None) -> dict[str, int]:
    import json as _json

    if path is None or not path.exists():
        return {}
    try:
        data = _json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    ranks = data.get("ranks") or data
    out: dict[str, int] = {}
    if isinstance(ranks, dict):
        for k, v in ranks.items():
            try:
                out[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
    return out


# ================================================================
# 4. 个股策略扩展槽
# ================================================================

def build_strategy_block(data_dir: Path, as_of: date, repo=None) -> list[dict]:
    """个股策略复盘扩展槽。

    当前 `data/user_data/strategy_pool.json` 为空 (无在跑策略), 恒返回 []:
    复盘存档 `sections.strategy = null`, 前端在该字段非空时才渲染该节。
    等真有策略时按同一结构返回:
        [{"id": str, "name": str, "as_of": str, "signal": str, "detail": str}]
    """
    return []


# ================================================================
# 汇总
# ================================================================

def build_recap_materials(data_dir: Path, repo, as_of: date,
                          prices: dict[str, float | None] | None = None,
                          s10: dict | None = None) -> dict:
    """一次性装配全部复盘素材。任一子项失败只降级该子项, 不影响复盘主流程。"""
    out: dict = {"as_of": as_of.isoformat(), "news": None, "holdings": None,
                 "holdings_date": None, "s10": None, "s10_nav_date": None,
                 "strategy": []}

    hold_ind: list[str] = []
    watch_ind: list[str] = []
    try:
        ind_by_sym = _industry_map(data_dir)
        for sym in _watchlist(data_dir):
            if ind_by_sym.get(sym):
                watch_ind.append(ind_by_sym[sym])
        for lot in _lots(data_dir):
            sym = str(lot.get("symbol") or "")
            if ind_by_sym.get(sym):
                hold_ind.append(ind_by_sym[sym])
    except Exception as e:  # noqa: BLE001
        logger.warning("行业归类失败: %s", e)

    try:
        out["news"] = load_news_by_layer(data_dir, as_of, watch_ind, hold_ind)
    except Exception as e:  # noqa: BLE001
        logger.warning("新闻素材装配失败: %s", e)

    try:
        text, qdate, stale = build_holdings_block(data_dir, as_of, repo)
        out["holdings"], out["holdings_date"], out["holdings_stale"] = text, qdate, stale
    except Exception as e:  # noqa: BLE001
        logger.warning("持仓素材装配失败: %s", e)

    try:
        out["s10"], out["s10_nav_date"] = build_s10_block(repo, as_of, data_dir, prices,
                                                         s10=s10)
    except Exception as e:  # noqa: BLE001
        logger.warning("S10 素材装配失败: %s", e)

    try:
        out["strategy"] = build_strategy_block(data_dir, as_of, repo)
    except Exception as e:  # noqa: BLE001
        logger.warning("策略素材装配失败: %s", e)

    return out
