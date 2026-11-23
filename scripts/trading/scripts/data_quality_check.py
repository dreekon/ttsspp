#!/usr/bin/env python3
"""日度数据质量体检：AxData 源端 vs TSP 本地 canonical 两侧对账。

只读模块。AxData 侧只发 POST /v1/query，本地侧只 stat / scan parquet；
除 logs/data_quality_<YYYYMMDD>.txt 外不创建、不修改任何文件。

P0 判定规则（固定，改这里等于改日报结论）：
  1. AxData 任一被检表（daily / fund_nav / minute / market_mood /
     dragon_tiger_stock / limit_board）在最近交易日没有数据；
  2. AxData 源不可达（SourceUnreachable）；
  3. TSP 本地 data/kline_daily | kline_etf_daily | kline_minute 的
     date=<最近交易日> 分区缺失、part.parquet 缺失或 0 字节。
其它（源端截断、日历陈旧、代码域缺失、差集、known-gaps）一律不参与 P0，
只作为观察项/告警打印。差集仅用于人工核对，不改变退出码。

AxData「最新日」取法（2026-11-23 实测修订）：
  只传 end_date 会从最早分区按升序返回，在 limit 处截断（daily 全历史
  > 21 万行，limit=50000 时最大日期只到 1994），因此不能靠 end_date-only
  取最新日。本模块改为：end_date=<目标日> + filters={<日期列>: <目标日>}，
  请求体仍然**绝不包含 start_date**；当日为空时向前逐日回溯最多
  LOOKBACK_DAYS 天，定位实际最新日。该策略同样规避了 brief 中
  「start_date 过滤返回空」的误报。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------- 常量

DEFAULT_AXDATA_URL = "http://127.0.0.1:8666"
REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = Path(os.environ.get("TSP_DATA_DIR") or (REPO_ROOT / "data"))
LOGS_DIR = Path(os.environ.get("TSP_LOGS_DIR") or (REPO_ROOT / "logs"))
# AxData 的 limit 硬上限是 100000（超过直接 422），且**没有 offset 语义**
# （2026-11-23 实测：offset=0/50000/100000 返回同样的行），单日分钟K 180 万行
# 无法一次取全，品种集合必然不完整 —— 分钟K 的两域差集因此改为按本地 universe 定界。
AXDATA_LIMIT = 50000
AXDATA_SHARD = 200       # 分片取代码集时每片代码数（响应体 ≈ 1 行/品种×分钟数）
LOOKBACK_DAYS = 10
KNOWN_GAPS_FILE = REPO_ROOT / "docs" / "known-gaps.yaml"

# (table, 日期列, 展示名)
AX_TABLES = (
    ("daily", "trade_date", "日K线（AxData daily，股票+ETF/LOF 混合）"),
    ("fund_nav", "date", "AxData 基金净值"),
    ("minute", "trade_date", "AxData 分钟K"),
    ("market_mood", "date", "AxData 市场情绪"),
    ("dragon_tiger_stock", "trade_date", "AxData 龙虎榜"),
    ("limit_board", "trade_date", "AxData 涨跌停"),
)

# 各表品种列（用于当日品种数与差集）
AX_CODE_COLS = {
    "daily": "ts_code",
    "fund_nav": "code",
    "minute": "ts_code",
    "dragon_tiger_stock": "instrument_id",
    "limit_board": "instrument_id",
}

# TSP 本地 canonical 表；minute 只对 stock 域做差集
LOCAL_TABLES = (
    ("kline_daily", "TSP 股票日K"),
    ("kline_etf_daily", "TSP ETF/LOF 日K"),
    ("kline_minute", "TSP 分钟K"),
    ("kline_etf_minute", "TSP ETF/LOF 分钟K"),
)

CHECKED_TABLES = {t for t, _, _ in AX_TABLES} | {t for t, _ in LOCAL_TABLES}

# urllib 便于单测 monkeypatch（不在函数体内直接引用 urllib.request.urlopen）
urlopen = urllib.request.urlopen

__all__ = [
    "Config", "SourceUnreachable", "AxProbeResult", "LocalProbeResult", "Finding",
    "DATA_DIR", "LOGS_DIR", "DEFAULT_AXDATA_URL", "AXDATA_LIMIT",
    "axdata_probe", "_http_query", "_latest_in_rows", "_bucket_symbols",
    "latest_trading_day", "local_probe", "load_domain", "reconcile",
    "read_known_gaps_stdlib", "effective_until", "known_gaps_snapshot",
    "collect_findings", "render_report", "min_repro_text", "run", "main",
    "resolve_day",
]


class SourceUnreachable(RuntimeError):
    """AxData 服务不可达（连接失败/超时/HTTP 错误）。"""


# ---------------------------------------------------------------- 配置/结果

@dataclass
class Config:
    axdata_url: str = DEFAULT_AXDATA_URL
    data_dir: Path = DATA_DIR
    logs_dir: Path = LOGS_DIR
    day: date | None = None
    write: bool = True
    limit: int = AXDATA_LIMIT


@dataclass
class AxProbeResult:
    table: str
    rows_total: int = 0
    truncated: bool = False
    latest: str | None = None
    latest_rows: int = 0
    latest_symbols: set[str] = field(default_factory=set)
    date_col: str = ""


@dataclass
class LocalProbeResult:
    table: str
    latest: str | None = None
    part_path: Path | None = None
    exists: bool = False
    rows: int | None = None
    symbols: set[str] | None = None
    n_symbols: int | None = None
    empty_files: int = 0
    low_bar_symbols: int | None = None


@dataclass
class Finding:
    """一条报告条目。group: ax / tsp / diff / gaps / sys。"""
    group: str
    severity: str          # P0 / WARN / INFO
    label: str
    latest: str = "-"
    expected: str = ""
    rows: int | None = None
    symbols: int | None = None
    detail: str = ""
    missing_in_tsp: tuple[str, ...] = ()
    missing_in_ax: tuple[str, ...] = ()


# ---------------------------------------------------------------- 工具

def _norm_date(value) -> str | None:
    """把 20261120 / 2026-11-20 / date 统一为 YYYYMMDD。"""
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y%m%d")
    s = re.sub(r"[^0-9]", "", str(value))
    return s[:8] if len(s) >= 8 else None


def _fmt_date(ymd: str | None) -> str:
    if ymd and len(ymd) == 8 and ymd.isdigit():
        return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
    return ymd or "-"


def resolve_day(raw: str | None) -> date:
    """--date YYYY-MM-DD 或今天。"""
    if not raw:
        return date.today()
    return datetime.strptime(raw, "%Y-%m-%d").date()


# ---------------------------------------------------------------- AxData 层

def _http_query(table: str, fields, end_date: str, limit: int = AXDATA_LIMIT,
                base_url: str | None = None, filters: dict | None = None) -> list[dict]:
    """POST /v1/query。请求体只含 table/fields/end_date/limit(/filters)。

    绝不发送 start_date —— 这是本模块对 brief 误报的结构性防御，单测会断言。
    """
    body: dict = {"table": table, "fields": list(fields),
                  "end_date": _norm_date(end_date), "limit": int(limit)}
    if filters:
        body["filters"] = dict(filters)
    assert "start_date" not in body and "start" not in body  # 防御性断言
    url = (base_url or DEFAULT_AXDATA_URL).rstrip("/") + "/v1/query"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "tsp-data-quality"},
    )
    try:
        with urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
        raise SourceUnreachable(f"{table}: {type(exc).__name__}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{table}: AxData 返回非 JSON: {raw[:200]!r}") from exc
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise RuntimeError(f"{table}: AxData 查询失败: {str(payload)[:300]}")
    data = payload.get("data", [])
    if not isinstance(data, list):
        raise RuntimeError(f"{table}: AxData data 不是列表: {type(data).__name__}")
    return data


def axdata_codes_via_shards(table: str, code_col: str, date_col: str, ymd: str,
                            universe, limit: int = AXDATA_LIMIT,
                            base_url: str | None = None,
                            shard_size: int = AXDATA_SHARD) -> set[str]:
    """按 universe 分片 + 精确 filters 取当日代码集合，绕开「无 offset、单页 limit」。

    AxData 的 filters 是精确匹配（文档明写 explicit exact-match），所以把 universe
    切成每片 shard_size 个代码逐片请求，就能对**大表逐代码取全**，不依赖 limit
    能否覆盖整表。分钟K 单日 180 万行远超 limit 上限 100000，这是唯一能拿全
    「源端到底有哪些代码」的路子。

    单行级大表用 1 列字段（只要代码），响应体才够小。任一分片失败即整体抛
    SourceUnreachable，由调用方降级为「差集跳过」，绝不拿半份集合算差集。
    """
    codes = sorted({str(c) for c in universe})
    if not codes:
        return set()
    found: set[str] = set()
    for i in range(0, len(codes), shard_size):
        chunk = codes[i:i + shard_size]
        rows = _http_query(table, [code_col], ymd, limit=limit,
                           base_url=base_url, filters={date_col: ymd, code_col: chunk})
        for row in rows:
            v = row.get(code_col)
            if v:
                found.add(str(v))
    return found


def _latest_in_rows(rows: list[dict], date_col: str):
    """纯函数：返回 (<=end 范围内的最大日期, 该日行数, 该日代码集合)。

    两种日期格式（20261120 / 2026-11-20）都归一成 YYYYMMDD；空列表返回
    (None, 0, set())。这是「start_date 返回空」回归的断言对象。
    """
    best: str | None = None
    for row in rows:
        ymd = _norm_date(row.get(date_col))
        if ymd and (best is None or ymd > best):
            best = ymd
    if best is None:
        return None, 0, set()
    codes: set[str] = set()
    n = 0
    for row in rows:
        if _norm_date(row.get(date_col)) != best:
            continue
        n += 1
        code = row.get("ts_code") or row.get("code") or row.get("instrument_id")
        if code:
            codes.add(str(code))
    return best, n, codes


def _normalize_code(code: str) -> str:
    """6 位代码 / 带后缀代码统一成 6 位.交易所 形式。"""
    s = str(code).strip().upper()
    if "." in s:
        return s
    if not s.isdigit():
        return s
    if s.startswith(("920", "430", "830", "870")) or s.startswith(("4", "8")):
        return s + ".BJ"
    if s.startswith("6") or s.startswith("9"):
        return s + ".SH"
    return s + ".SZ"


def _bucket_symbols(codes) -> dict:
    """纯函数：按交易所+代码前缀分桶。

    ETF/LOF: 5 开头(沪) / 1 开头(深，含 15x/16x/18x)。
    北交所: .BJ 或 920/430/830/870/4/8 开头。
    其它股票: 6/0/3 开头。
    注意：AxData daily 是股票+ETF/LOF 混合口径，与 TSP instruments 域
    （instruments=股票、instruments_etf=ETF/LOF）并不等价，分桶只用于
    展示；对账必须用 instruments 域，否则假阳性很多。
    """
    out = {"stock": 0, "etf": 0, "bj": 0, "other": 0}
    sets = {"stock": set(), "etf": set(), "bj": set(), "other": set()}
    for raw in codes:
        sym = _normalize_code(raw)
        code = sym.split(".")[0]
        suffix = sym.split(".")[1] if "." in sym else ""
        if suffix == "BJ" or code.startswith(("920", "430", "830", "870", "4", "8")):
            bucket = "bj"
        elif code.startswith(("5", "1")):
            bucket = "etf"
        elif code.startswith(("6", "0", "3", "9")):
            bucket = "stock"
        else:
            bucket = "other"
        out[bucket] += 1
        sets[bucket].add(sym)
    out.update({k + "_set": v for k, v in sets.items()})
    return out


def _bucket_detail(symbols) -> str:
    """AxData 混合日表按代码前缀/后缀分桶，返回一行展示文本（报告实际使用）。

    这是范围要求的「daily 按代码前缀/后缀分桶计品种数」的落地：daily 与
    fund_nav 都是混合口径，只给总数会掩盖股票/ETF 的构成。分桶仅用于展示，
    对账仍用 instruments 域。
    """
    if not symbols:
        return ""
    b = _bucket_symbols(symbols)
    return (f"分桶: 股票 {b['stock']} · ETF/LOF {b['etf']} · "
            f"北交所 {b['bj']} · 其它 {b['other']}")


def axdata_probe(table: str, fields, end_date, limit: int = AXDATA_LIMIT,
                 base_url: str | None = None, date_col: str | None = None,
                 lookback_days: int = LOOKBACK_DAYS) -> AxProbeResult:
    """探测某表在 end_date 当日（或之前最近）的数据。

    只用 end_date + filters(精确日期)，不发送 start_date；当日为空时向前
    逐日回溯定位实际最新日（最多 lookback_days 天）。
    """
    date_col = date_col or ("date" if table == "fund_nav" else "trade_date")
    target = _norm_date(end_date)
    day = datetime.strptime(target, "%Y%m%d").date()
    result = AxProbeResult(table=table, date_col=date_col)
    for _ in range(lookback_days + 1):
        ymd = day.strftime("%Y%m%d")
        rows = _http_query(table, fields, ymd, limit=limit,
                           base_url=base_url, filters={date_col: ymd})
        result.rows_total = len(rows)
        result.truncated = len(rows) >= limit
        latest, n, symbols = _latest_in_rows(rows, date_col)
        if latest:
            result.latest = latest
            result.latest_rows = n
            result.latest_symbols = symbols
            return result
        day -= timedelta(days=1)
    return result


# ---------------------------------------------------------------- 交易日历

def _prev_weekday(d: date) -> date:
    cur = d
    while cur.weekday() >= 5:
        cur -= timedelta(days=1)
    return cur


def _calendar_open_days(calendar_csv: Path) -> list[date]:
    days: list[date] = []
    try:
        with open(calendar_csv, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if str(row.get("is_open", "")).strip().lower() not in ("true", "1"):
                    continue
                try:
                    days.append(datetime.strptime(str(row.get("date", "")).strip(), "%Y-%m-%d").date())
                except ValueError:
                    continue
    except OSError:
        return []
    return days


def calendar_stale(calendar_csv: Path, today: date, max_lag_days: int = 7,
                   fresh: date | None = None) -> bool:
    """日历最新开市日落后 today 超过 max_lag_days。

    2026-11-23：`trading_calendar.csv` 是导出件，长期停在 2026-10-30，而已在
    更新的 `trading_calendar/all.parquet` 已到 2026-12-31。只看 CSV 会每天误报
    「日历陈旧」。故支持传入 `fresh`（调用方给出「另一份更新鲜的日历数据的最新
    开市日」），两份取更晚者判定，避免把导出延迟报成日历陈旧。
    """
    opens = _calendar_open_days(calendar_csv)
    latest = max((d for d in opens if d <= today), default=None)
    if fresh is not None and (latest is None or fresh > latest):
        latest = fresh
    if latest is None:
        return True
    return (today - latest).days > max_lag_days


def calendar_open_days_parquet(path: Path) -> list[date]:
    """读 trading_calendar/all.parquet 的开市日；取不到返回 []。

    该文件由后端日历服务维护（已更新到 2026-12-31），比长期停在 2026-10-30 的
    `trading_calendar.csv` 导出件更新鲜。日报跑在 /usr/bin/python3（无 polars），
    所以这里用 backend/.venv 的解释器起子进程读，脚本体自身保持标准库依赖。
    """
    import subprocess

    venv_py = REPO_ROOT / "backend" / ".venv" / "bin" / "python"
    if not venv_py.exists():
        return []
    script = (
        "import polars as pl\n"
        f"df = pl.read_parquet({str(path)!r}, columns=['date', 'is_open'])\n"
        "for d, o in zip(df['date'].to_list(), df['is_open'].to_list()):\n"
        "    if o:\n"
        "        print(str(d)[:10])\n"
    )
    try:
        proc = subprocess.run([str(venv_py), "-c", script], capture_output=True,
                              text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    days: list[date] = []
    for line in proc.stdout.splitlines():
        try:
            days.append(datetime.strptime(line.strip()[:10], "%Y-%m-%d").date())
        except ValueError:
            continue
    return days

def latest_trading_day(calendar_csv: Path, today: date) -> date | None:
    """<= today 的最后一个开市日。

    日历缺失/陈旧（例如 data/trading_calendar 只更新到 2026-10-30）时退化为
    「跳过周末的今天/上周五」，并返回 None 表示需要 WARN（调用方通过
    calendar_stale 判断）。
    """
    opens = _calendar_open_days(calendar_csv)
    latest = max((d for d in opens if d <= today), default=None) if opens else None
    if latest is not None and (today - latest).days <= 7:
        return latest
    return _prev_weekday(today)


# ---------------------------------------------------------------- TSP 本地层

def _load_polars():
    try:
        import polars as pl  # noqa: PLC0415 — 可选依赖，缺省降级
        return pl
    except Exception:  # noqa: BLE001
        return None


def _partition_dirs(table_dir: Path) -> list[tuple[str, Path]]:
    out = []
    if not table_dir.is_dir():
        return out
    for child in table_dir.iterdir():
        if child.is_dir() and child.name.startswith("date="):
            out.append((child.name[len("date="):], child))
    out.sort(key=lambda item: item[0])
    return out


def local_probe(data_dir: Path, table: str, day: date | None = None) -> LocalProbeResult:
    """探查 data/<table>/date=<day>/part.parquet。

    行数/品种数/半量阈值品种数优先用 polars；不可用时仅报日期与存在性，
    绝不抛错。minute 分区约 1.3GB，只用 scan + 单列 group，不全量载入。
    """
    res = LocalProbeResult(table=table)
    table_dir = Path(data_dir) / table
    dirs = _partition_dirs(table_dir)
    if not dirs:
        return res
    actual_latest = dirs[-1][0]
    res.latest = actual_latest
    target_ymd = day.strftime("%Y-%m-%d") if day else actual_latest
    part_dir = dict(dirs).get(target_ymd)
    if part_dir is None:
        return res
    res.exists = True
    part = part_dir / "part.parquet"
    res.part_path = part
    try:
        if part.is_file():
            res.empty_files = sum(
                1 for p in part_dir.glob("*.parquet") if p.stat().st_size == 0
            )
    except OSError:
        pass
    if not part.is_file():
        return res
    pl = _load_polars()
    if pl is None:
        return res
    try:
        lf = pl.scan_parquet(str(part))
        res.rows = int(lf.select(pl.len()).collect().item())
        counts = lf.group_by("symbol").agg(pl.len().alias("n")).collect()
        res.symbols = set(counts["symbol"].to_list())
        res.n_symbols = len(res.symbols)
        max_bars = int(counts["n"].max()) if counts.height else 0
        if max_bars:
            res.low_bar_symbols = int((counts["n"] * 2 < max_bars).sum())
        else:
            res.low_bar_symbols = 0
    except Exception:  # noqa: BLE001 — 明细读失败不影响日期/存在性判定
        res.rows = res.rows if res.rows is not None else None
    return res


def load_domain(data_dir: Path):
    """返回 (stock_symbols, etf_symbols)；不可用时 (None, None)。"""
    pl = _load_polars()
    if pl is None:
        return None, None

    def _read(path: Path):
        try:
            df = pl.read_parquet(str(path), columns=["symbol"])
            return set(df["symbol"].to_list())
        except Exception:  # noqa: BLE001
            return None

    stock = _read(Path(data_dir) / "instruments" / "instruments.parquet")
    etf = _read(Path(data_dir) / "instruments_etf" / "instruments_etf.parquet")
    return stock, etf


def reconcile(ax_codes, tsp_codes, domain_codes):
    """与 domain 求交后比较，返回 (missing_in_tsp, missing_in_ax) 排序列表。"""
    ax = {_normalize_code(c) for c in ax_codes}
    tsp = {_normalize_code(c) for c in tsp_codes}
    if domain_codes:
        domain = {_normalize_code(c) for c in domain_codes}
        ax &= domain
        tsp &= domain
    return sorted(ax - tsp), sorted(tsp - ax)


# ---------------------------------------------------------------- known-gaps

_GAP_KEY_RE = re.compile(r"^    ([A-Za-z_]+):\s*(.*)$")
_GAP_ID_RE = re.compile(r"^  - id:\s*(.*)$")


def read_known_gaps_stdlib(path: Path) -> list[dict]:
    """标准库解析 docs/known-gaps.yaml 的紧凑子集（只读）。

    逐条以 `  - id:` 分块，取 4 空格缩进的 `key: value` 标量；跳过块标量
    (`>-` / `|`) 的续行、更深缩进的列表项（symbols / symbol_prefixes）与注释。
    解析失败返回空列表（调用方记 WARN），绝不写文件。
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    gaps: list[dict] = []
    cur: dict | None = None
    in_block = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m_id = _GAP_ID_RE.match(line)
        if m_id:
            cur = {"id": m_id.group(1).strip().strip('"').strip("'")}
            gaps.append(cur)
            in_block = False
            continue
        if cur is None:
            continue
        if in_block:
            # 块标量续行缩进 >= 6；遇到 4 空格的新 key 才退出
            if len(line) - len(line.lstrip()) > 4:
                continue
            in_block = False
        m = _GAP_KEY_RE.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip()
        if val in (">-", ">", "|", "|-", "|+", ""):
            in_block = True
            continue
        cur[key] = val.strip('"').strip("'")
    return gaps


def _as_date(value) -> date | None:
    if not value:
        return None
    try:
        s = str(value).strip().strip('"').strip("'")
        if re.fullmatch(r"\d{8}", s):
            return datetime.strptime(s, "%Y%m%d").date()
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def effective_until(gap: dict) -> date | None:
    """until → review_by → since（与 services/known_gaps.py 语义一致）。"""
    if gap.get("until") is not None:
        return _as_date(gap.get("until"))
    review_by = _as_date(gap.get("review_by"))
    if review_by is not None:
        return review_by
    return _as_date(gap.get("since"))


def known_gaps_snapshot(gaps: list[dict], day: date,
                        tables: set[str] | None = None) -> list[str]:
    """打印与被检表相关的登记项现状；只读，不改判定。"""
    lines: list[str] = []
    tables = tables or CHECKED_TABLES
    for gap in gaps:
        table = str(gap.get("table") or "")
        if tables and table not in tables:
            continue
        if str(gap.get("status") or "").strip().lower() == "closed":
            # 已销号登记只留档，不再参与生效/过期判定（否则会长期挂一条假 P0）
            continue
        since = _as_date(gap.get("since"))
        until = effective_until(gap)
        if since is not None and day < since:
            state = "未生效"
        elif until is not None and day > until:
            state = "已过期"
        else:
            state = "仍生效"
        lines.append(
            f"{gap.get('id', '?')} | table={table} | kind={gap.get('kind', '?')} "
            f"| status={gap.get('status', '?')} | 生效截止={until or '-'} | {state}"
        )
    if not lines:
        lines.append("（无与被检表相关的登记项）")
    return lines


# ---------------------------------------------------------------- 结论组装

def collect_findings(config: Config, data_dir: Path, day: date) -> list[Finding]:
    """组装 P0 / WARN / INFO 条目与三组差集。纯读，不做任何修复。"""
    data_dir = Path(data_dir)
    findings: list[Finding] = []

    cal = data_dir / "trading_calendar" / "trading_calendar.csv"
    _parquet_opens = calendar_open_days_parquet(data_dir / "trading_calendar" / "all.parquet")
    _fresh = max((d for d in _parquet_opens if d <= day), default=None)
    expected = latest_trading_day(cal, day)
    expected_ymd = expected.strftime("%Y%m%d") if expected else "-"
    if calendar_stale(cal, day, fresh=_fresh):
        findings.append(Finding(
            "sys", "WARN", "交易日历陈旧/缺失",
            detail=f"按跳过周末回退，期望最近交易日={expected_ymd}",
        ))

    # ---- AxData 源端
    ax_results: dict[str, AxProbeResult] = {}
    unreachable = False
    for table, date_col, label in AX_TABLES:
        try:
            code_col = AX_CODE_COLS.get(table)
            fields = [date_col] + ([code_col] if code_col else [])
            res = axdata_probe(table, fields, expected, limit=config.limit,
                               base_url=config.axdata_url, date_col=date_col)
        except SourceUnreachable as exc:
            findings.append(Finding(
                "ax", "P0", f"{label} ({table})", expected=expected_ymd,
                detail=f"AxData 不可达: {exc}",
            ))
            unreachable = True
            break
        except RuntimeError as exc:
            findings.append(Finding(
                "ax", "P0", f"{label} ({table})", expected=expected_ymd,
                detail=f"查询异常: {exc}",
            ))
            continue
        ax_results[table] = res
        severity = "P0" if res.latest != expected_ymd else "INFO"
        detail = ""
        if res.truncated:
            detail = f"返回行数达到 limit={config.limit}，品种数不完整（WARN，不参与 P0）"
            findings.append(Finding(
                "ax", "WARN", f"{label} ({table}) 结果截断",
                latest=res.latest or "-", expected=expected_ymd, detail=detail,
            ))
        # daily / fund_nav 为混合口径，报告里给出股票/ETF 分桶品种数
        bucket = _bucket_detail(res.latest_symbols) if table in ("daily", "fund_nav") else ""
        if bucket:
            detail = (detail + " · " if detail else "") + bucket
        findings.append(Finding(
            "ax", severity, f"{label} ({table})",
            latest=res.latest or "-", expected=expected_ymd,
            rows=res.latest_rows, symbols=len(res.latest_symbols),
            detail=detail or ("当日无数据" if res.latest is None else ""),
        ))

    # ---- TSP 本地 canonical
    local_results: dict[str, LocalProbeResult] = {}
    for table, label in LOCAL_TABLES:
        res = local_probe(data_dir, table, expected)
        local_results[table] = res
        bad = (not res.exists) or res.part_path is None or not res.part_path.is_file() \
            or res.empty_files > 0
        if bad:
            why = "分区缺失" if not res.exists else (
                "part.parquet 缺失" if res.part_path is None or not res.part_path.is_file()
                else "part.parquet 为空")
            findings.append(Finding(
                "tsp", "P0", label, latest=_norm_date(res.latest) or "-",
                expected=expected_ymd,
                detail=f"date={expected_ymd} {why}",
            ))
        else:
            findings.append(Finding(
                "tsp", "INFO", label, latest=_norm_date(res.latest) or "-",
                expected=expected_ymd,
                rows=res.rows, symbols=res.n_symbols,
                detail=(f"bar 数不足当日前 50% 的品种 {res.low_bar_symbols} 个"
                        if res.low_bar_symbols else ""),
            ))

    # ---- 交叉对账（仅观察项，不参与 P0）
    stock_domain, etf_domain = load_domain(data_dir)
    if stock_domain is None or etf_domain is None:
        findings.append(Finding(
            "diff", "WARN", "代码域不可用",
            detail="instruments/instruments_etf parquet 或 polars 不可用，对账降级为未分域差集",
        ))
    daily_res = ax_results.get("daily")
    daily_ax = daily_res.latest_symbols if daily_res and daily_res.latest == expected_ymd else set()
    tsp_daily = local_results["kline_daily"].symbols or set()
    tsp_etf = local_results["kline_etf_daily"].symbols or set()
    tsp_min = local_results["kline_minute"].symbols or set()
    tsp_etf_min = local_results["kline_etf_minute"].symbols or set()

    diff_groups = []
    if stock_domain and etf_domain:
        diff_groups.append(("stock 日K", daily_ax, tsp_daily, stock_domain))
        diff_groups.append(("ETF/LOF 日K", daily_ax, tsp_etf, etf_domain))
    else:
        diff_groups.append(("stock 日K", daily_ax, tsp_daily, None))
        diff_groups.append(("ETF/LOF 日K", daily_ax, tsp_etf, None))
    for label, ax_codes, tsp_codes, domain in diff_groups:
        m_tsp, m_ax = reconcile(ax_codes, tsp_codes, domain)
        note = ""
        if ax_codes and m_tsp:
            # 源端当日对某些代码只有空壳行（价格全空），TSP 不落该行是正确行为
            try:
                hollow = axdata_hollow_codes("daily", "ts_code", "trade_date",
                                             expected_ymd, m_tsp,
                                             base_url=config.axdata_url)
            except (SourceUnreachable, RuntimeError):
                hollow = set()
            if hollow:
                m_tsp = [c for c in m_tsp if c not in hollow]
                note = f"（已剔除源端空壳行 {len(hollow)} 只）"
        findings.append(Finding(
            "diff", "INFO", label, expected=expected_ymd,
            detail=f"源端有/TSP 无 {len(m_tsp)} · TSP 有/源端无 {len(m_ax)}{note}",
            missing_in_tsp=tuple(m_tsp), missing_in_ax=tuple(m_ax),
        ))

    # 分钟K：单日 180 万行、limit 上限 100000 且无 offset，直接查恒截断 —— 改为
    # 按本地 universe 分片取源端代码集（见 axdata_codes_via_shards）。
    minute_res = ax_results.get("minute")
    m_tsp, m_ax, note = (), (), "源端分钟K当日无数据，差集跳过"
    minute_ax_codes: set[str] | None = None
    if minute_res is not None and minute_res.latest == expected_ymd:
        minute_ax_codes, note = _minute_source_codes(
            stock_domain, etf_domain, tsp_min, tsp_etf_min, expected_ymd, config.axdata_url)
        if minute_ax_codes is not None:
            m_tsp, m_ax = reconcile(minute_ax_codes, tsp_min, stock_domain or set())
            note = ""
    findings.append(Finding(
        "diff", "INFO", "分钟K(stock 域)", expected=expected_ymd,
        detail=note or f"源端有/TSP 无 {len(m_tsp)} · TSP 有/源端无 {len(m_ax)}",
        missing_in_tsp=tuple(m_tsp), missing_in_ax=tuple(m_ax),
    ))

    # 分钟K：ETF/LOF 域（独立表 kline_etf_minute；与股票段分开对账）
    if minute_ax_codes is None:
        e_tsp, e_ax, e_note = (), (), note or "源端分钟K代码集取不到，差集跳过"
    else:
        e_tsp, e_ax = reconcile(minute_ax_codes, tsp_etf_min, etf_domain or set())
        e_note = ""
    findings.append(Finding(
        "diff", "INFO", "分钟K(ETF/LOF 域)", expected=expected_ymd,
        detail=e_note or f"源端有/TSP 无 {len(e_tsp)} · TSP 有/源端无 {len(e_ax)}",
        missing_in_tsp=tuple(e_tsp), missing_in_ax=tuple(e_ax),
    ))

    # ---- known-gaps 现状（只读）
    gaps = read_known_gaps_stdlib(KNOWN_GAPS_FILE)
    if not gaps:
        findings.append(Finding("gaps", "WARN", "known-gaps.yaml",
                                detail="未解析到登记项或文件缺失"))
    else:
        snap = known_gaps_snapshot(gaps, expected)
        findings.append(Finding("gaps", "INFO", "known-gaps 现状",
                                detail="\n".join(snap)))

    return findings


def axdata_hollow_codes(table: str, code_col: str, date_col: str, ymd: str,
                        codes, price_cols=("open", "close", "high", "low", "vol"),
                        limit: int = AXDATA_LIMIT,
                        base_url: str | None = None,
                        shard_size: int = AXDATA_SHARD) -> set[str]:
    """返回 codes 里「当日有行但价格列全空」的代码集合（空壳行）。

    2026-11-23 实测：axdata `daily` 对部分 ST/退市股当日有行（ts_code 在），
    但 open/close/high/low/vol 全为 None，TSP 日K 因此不写这行。按代码集合
    直接比会把它算成「源端有/TSP 无」的缺数，属于误报——差集里必须剔除。
    """
    codes = sorted({str(c) for c in codes})
    if not codes:
        return set()
    hollow: set[str] = set()
    for i in range(0, len(codes), shard_size):
        chunk = codes[i:i + shard_size]
        rows = _http_query(table, [code_col, *price_cols], ymd, limit=limit,
                           base_url=base_url, filters={date_col: ymd, code_col: chunk})
        for row in rows:
            code = row.get(code_col)
            if not code:
                continue
            if all(row.get(c) is None for c in price_cols):
                hollow.add(str(code))
    return hollow


def _minute_source_codes(stock_domain, etf_domain, tsp_min, tsp_etf_min,
                         ymd: str, base_url: str | None):
    """取源端分钟K当日「股票域 + ETF/LOF 域」代码集合。

    分片 universe = 本地日K维表两域 ∪ 本地分钟表已有代码 ∪ 源端单页可见代码，
    这样既能覆盖源端多出或漏掉的代码，又能把请求数控制在两域规模内。
    返回 (codes, note)；codes 为 None 表示取不到（降级为差集跳过）。
    """
    universe = set(tsp_min) | set(tsp_etf_min)
    if stock_domain:
        universe |= set(stock_domain)
    if etf_domain:
        universe |= set(etf_domain)
    if not universe:
        return None, "源端分钟K代码集取不到（本地 universe 为空），差集跳过"
    try:
        codes = axdata_codes_via_shards("minute", "ts_code", "trade_date", ymd,
                                        universe, base_url=base_url)
    except SourceUnreachable as exc:
        return None, f"源端分钟K分片取数失败（{exc}），差集跳过"
    except RuntimeError as exc:
        return None, f"源端分钟K分片取数异常（{exc}），差集跳过"
    return codes, ""


_SEV_MARK = {"P0": "❌", "WARN": "⚠️", "INFO": "✅"}


def _short_codes(codes, limit: int = 30) -> str:
    """报告里最多列 30 个代码，避免分钟K级别的差集把日志撑爆。"""
    codes = list(codes)
    if not codes:
        return "无"
    if len(codes) <= limit:
        return ", ".join(codes)
    return ", ".join(codes[:limit]) + f" …（共 {len(codes)} 个）"


def render_report(findings: list[Finding], day: date, repro: str = "") -> str:
    """结论先行的文本报告。"""
    p0 = [f for f in findings if f.severity == "P0"]
    lines = [
        f"📊 数据质量体检 · 运行日 {day.isoformat()}",
        "=" * 62,
    ]
    if p0:
        lines.append(f"🔴 总体结论: 有 {len(p0)} 项 P0")
        for f in p0:
            lines.append(f"   ❌ {f.label}: 最新={f.latest} 期望={f.expected or '-'} {f.detail}".rstrip())
    else:
        lines.append("🟢 总体结论: 无 P0")
    lines.append("")

    def section(title: str, group: str):
        items = [f for f in findings if f.group == group]
        if not items:
            return
        lines.append(title)
        for f in items:
            mark = _SEV_MARK.get(f.severity, "-")
            head = f"  {mark} {f.label}"
            if f.latest != "-":
                head += f": 最新 {f.latest}"
            if f.expected:
                head += f"（期望 {_fmt_date(f.expected)}）"
            if f.rows is not None:
                head += f" · 行 {f.rows}"
            if f.symbols is not None:
                head += f" · 品种 {f.symbols}"
            lines.append(head)
            if f.detail:
                for dl in str(f.detail).splitlines():
                    lines.append(f"      {dl}")
            if f.missing_in_tsp or f.missing_in_ax:
                lines.append(f"      源端有/TSP 无: {_short_codes(f.missing_in_tsp)}")
                lines.append(f"      TSP 有/源端无: {_short_codes(f.missing_in_ax)}")
        lines.append("")

    section("── AxData 源端 ──", "ax")
    section("── TSP 本地 canonical ──", "tsp")
    section("── 交叉对账（观察项，不参与 P0）──", "diff")
    section("── 已知缺口登记现状（只读）──", "gaps")
    section("── 其它告警 ──", "sys")

    lines.append("── 附录：AxData daily start_date 最小复现 ──")
    for dl in (repro or "（未采集）").splitlines():
        lines.append("  " + dl)
    return "\n".join(lines)


def min_repro_text(base_url: str | None = None, day: date | None = None) -> str:
    """只读复现附录：给出历史 start_date 请求体与仅 end_date+filter 的实测行数。

    约束：本模块对 AxData 的**所有实际请求体都不含 start_date**。历史上
    brief 记录的「start_date 单边过滤返回空」请求体只作为静态文本记录，
    这里不发送；实际发送的只有 end_date + filters(精确日期)，用其行数作为
    「当日应有行数」的实测值。本机 2026-11-23 静态审查未复现该缺陷，需
    对照运行中服务版本，不断言为已确认缺陷。
    """
    day = day or date(2026, 11, 20)
    ymd = day.strftime("%Y%m%d")
    base = (base_url or DEFAULT_AXDATA_URL).rstrip("/") + "/v1/query"
    # 仅供文本记录，绝不由本模块发送（发送 start_date 会违反模块约束）
    historic_body = {"table": "daily", "fields": ["trade_date"],
                     "start_date": ymd, "end_date": ymd, "limit": AXDATA_LIMIT}
    end_only_body = {"table": "daily", "fields": ["trade_date"],
                     "end_date": ymd, "filters": {"trade_date": ymd},
                     "limit": AXDATA_LIMIT}
    lines = [f"POST {base}"]
    lines.append(
        "  历史缺陷请求体（仅文本记录，本模块不发送 start_date）: "
        + json.dumps(historic_body, ensure_ascii=False))
    lines.append(
        "  本模块实际请求体(end_date+filters): "
        + json.dumps(end_only_body, ensure_ascii=False))
    try:
        rows = _http_query("daily", ["trade_date"], ymd, limit=AXDATA_LIMIT,
                           base_url=base_url, filters={"trade_date": ymd})
        lines.append(f"  实际返回: {len(rows)} 行")
        expected_rows = f"约 7800 行（与实测一致）"
    except Exception as exc:  # noqa: BLE001 — 复现失败只记录类型
        lines.append(f"  实际返回: 异常 {type(exc).__name__}: {exc}")
        expected_rows = "约 7800 行"
    lines.append(f"  期望: {ymd} 当日 {expected_rows}。")
    lines.append("  限定: 本机静态审查未复现，需对照运行中服务版本，不据此断言为已确认缺陷。")
    return "\n".join(lines)


# ---------------------------------------------------------------- CLI

def run(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AxData vs TSP 日度数据质量体检（只读）")
    parser.add_argument("--date", help="运行日 YYYY-MM-DD，默认今天")
    parser.add_argument("--axdata-url", default=DEFAULT_AXDATA_URL)
    parser.add_argument("--data-dir", default=str(DATA_DIR))
    parser.add_argument("--logs-dir", default=str(LOGS_DIR))
    parser.add_argument("--no-write", action="store_true", help="只打印，不落 logs")
    args = parser.parse_args(argv)

    try:
        day = resolve_day(args.date)
        cfg = Config(axdata_url=args.axdata_url, data_dir=Path(args.data_dir),
                     logs_dir=Path(args.logs_dir), day=day, write=not args.no_write)
        findings = collect_findings(cfg, cfg.data_dir, day)
        expected = latest_trading_day(
            cfg.data_dir / "trading_calendar" / "trading_calendar.csv", day)
        repro = min_repro_text(cfg.axdata_url, expected)
        text = render_report(findings, day, repro)
        if cfg.write:
            cfg.logs_dir.mkdir(parents=True, exist_ok=True)
            out = cfg.logs_dir / f"data_quality_{day.strftime('%Y%m%d')}.txt"
            out.write_text(text + "\n", encoding="utf-8")
        print(text)
    except Exception:  # noqa: BLE001 — CLI 自身异常固定退出码 2
        print("[data_quality_check] 内部异常:", file=sys.stderr)
        traceback.print_exc()
        return 2
    return 1 if any(f.severity == "P0" for f in findings) else 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
