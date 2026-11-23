"""scripts/trading/scripts/data_quality_check.py 的回归测试。全离线。

重点覆盖：
- 跨年分表 + start_date 过滤返回空的历史坑（_latest_in_rows / axdata_probe 不发送 start_date）；
- TSP 分区缺失 → P0；退出码 0/1；
- 分桶、差集、known-gaps 只读语义。
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "trading" / "scripts"))

import data_quality_check as dqc  # noqa: E402

DAY = date(2026, 11, 22)          # 周日
EXPECTED = "20261120"             # 最近交易日（周五）
DL = dqc._fmt_date(EXPECTED)      # 2026-11-20


# ---------------------------------------------------------------- 夹具

def _write_calendar(data_dir: Path, day=date(2026, 11, 20)) -> None:
    cal = data_dir / "trading_calendar"
    cal.mkdir(parents=True, exist_ok=True)
    lines = ["date,is_open,source,updated_at", "2026-11-19,true,x,0", f"{day.isoformat()},true,x,0"]
    (cal / "trading_calendar.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_partition(data_dir: Path, table: str, day: str, rows: int, size_bytes: int = 64) -> Path:
    part = data_dir / table / f"date={day}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"\0" * max(size_bytes, 1))
    return part


class FakeResp:
    def __init__(self, payload):
        self._payload = payload
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
    def read(self, *a):
        return json.dumps(self._payload).encode()

    def close(self):
        pass


class FakeAxData:
    """按 (table, 精确日期) 返回数据；start_date 单边请求历史上一律返回空。"""

    def __init__(self, tables: dict):
        # tables: {table: {YYYYMMDD: [rows]}}
        self.tables = tables
        self.bodies: list[dict] = []

    def __call__(self, req, timeout=None):
        body = json.loads(req.data.decode())
        self.bodies.append(body)
        if "start_date" in body or "start" in body:
            return FakeResp({"success": True, "data": []})
        table = body["table"]
        ymd = str(body.get("end_date"))
        filt = body.get("filters") or {}
        date_col = "date" if table in ("fund_nav", "market_mood") else "trade_date"
        if filt and str(filt.get(date_col)) != ymd:
            return FakeResp({"success": True, "data": []})
        rows = self.tables.get(table, {}).get(ymd, [])
        return FakeResp({"success": True, "data": rows})


def _daily_rows(day: str, codes) -> list[dict]:
    return [{"ts_code": c, "trade_date": day} for c in codes]


ALL_AX_TABLES_OK = {
    "daily": {EXPECTED: _daily_rows(EXPECTED, ["000001.SZ", "510300.SH", "920982.BJ"])},
    "fund_nav": {EXPECTED: [{"code": "510300", "date": EXPECTED}]},
    "minute": {EXPECTED: [{"ts_code": "000001.SZ", "trade_date": EXPECTED}]},
    "market_mood": {EXPECTED: [{"date": EXPECTED}]},
    "dragon_tiger_stock": {EXPECTED: [{"trade_date": EXPECTED, "instrument_id": "000001.SZ"}]},
    "limit_board": {EXPECTED: [{"trade_date": EXPECTED, "instrument_id": "000001.SZ"}]},
}


def _full_data_dir(tmp_path: Path, missing: tuple[str, ...] = ()) -> Path:
    """构造四张 TSP 表都有 date=2026-11-20/part.parquet 的数据目录。"""
    data_dir = tmp_path / "data"
    _write_calendar(data_dir)
    for table in ("kline_daily", "kline_etf_daily", "kline_minute", "kline_etf_minute"):
        if table in missing:
            continue
        _write_partition(data_dir, table, DL, rows=3)
    return data_dir


@pytest.fixture(autouse=True)
def _no_polars(monkeypatch):
    """默认禁用 polars：脚本体在系统 python 下运行，明细降级路径也要被测到。"""
    monkeypatch.setattr(dqc, "_load_polars", lambda: None)


def _config(tmp_path: Path, ax_url="http://fake") -> dqc.Config:
    return dqc.Config(axdata_url=ax_url, data_dir=tmp_path / "data",
                      logs_dir=tmp_path / "logs", day=DAY)


# ---------------------------------------------------------------- 回归：跨年分表 / start_date

def test_latest_in_rows_across_year_shards():
    """2025/2026 两个 part 合并后的行里，最新日取 20261120 且行数正确。"""
    rows = (_daily_rows("20251231", ["000001.SZ", "000002.SZ"])
            + _daily_rows("20261119", ["000001.SZ"])
            + _daily_rows("20261120", ["000001.SZ", "000002.SZ", "000003.SZ"]))
    latest, n, symbols = dqc._latest_in_rows(rows, "trade_date")
    assert latest == "20261120"
    assert n == 3
    assert symbols == {"000001.SZ", "000002.SZ", "000003.SZ"}


def test_latest_in_rows_normalizes_dash_format_and_empty():
    rows = [{"date": "2026-11-19"}, {"date": "20261120"}, {"date": "2026-11-20"}]
    latest, n, _ = dqc._latest_in_rows(rows, "date")
    assert latest == "20261120"
    assert n == 2
    assert dqc._latest_in_rows([], "date") == (None, 0, set())


def test_axdata_probe_body_has_no_start_date(monkeypatch):
    """fake 对 start_date 返回 []；请求体不得含 start_date，仍能得到 20261120。"""
    fake = FakeAxData({"daily": {EXPECTED: _daily_rows(EXPECTED, ["000001.SZ", "000002.SZ"])}})
    monkeypatch.setattr(dqc, "urlopen", fake)
    res = dqc.axdata_probe("daily", ["trade_date"], EXPECTED, base_url="http://fake")
    assert res.latest == EXPECTED
    assert res.latest_rows == 2
    assert fake.bodies, "应至少发出一次请求"
    for body in fake.bodies:
        assert "start_date" not in body
        assert "start" not in body
        assert body["end_date"] == EXPECTED


def test_shards_take_codes_by_exact_filter(monkeypatch):
    """分钟K 单日 180 万行 + limit 上限 100000 + 无 offset：只能按代码分片取全集。"""
    calls = []

    def fake_query(table, fields, end_date, limit=0, base_url=None, filters=None, **kw):
        calls.append(dict(filters))
        # 源端「确实有」的代码：偶数号 + 一个本地 universe 里没有的代码
        present = {"000002.SZ", "000004.SZ", "000006.SZ", "159999.SZ"}
        return [{"ts_code": c} for c in filters["ts_code"] if c in present]

    monkeypatch.setattr(dqc, "_http_query", fake_query)
    universe = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ",
                "000005.SZ", "000006.SZ"]
    codes = dqc.axdata_codes_via_shards("minute", "ts_code", "trade_date", EXPECTED,
                                        universe, base_url="http://fake", shard_size=2)
    assert codes == {"000002.SZ", "000004.SZ", "000006.SZ"}
    assert len(calls) == 3                      # 6 个代码按 2 个一片 = 3 片
    assert all(c["trade_date"] == EXPECTED for c in calls)


def test_minute_reconcile_uses_sharded_codes(monkeypatch):
    """分钟K 差集必须基于分片取回的源端全集，而非被 limit 截断的首屏。"""
    monkeypatch.setattr(dqc, "axdata_codes_via_shards",
                        lambda *a, **k: {"000001.SZ", "000002.SZ", "159001.SZ"})
    codes, note = dqc._minute_source_codes(
        {"000001.SZ", "000002.SZ"}, {"159001.SZ"},
        {"000001.SZ"}, {"159001.SZ"}, EXPECTED, "http://fake")
    assert note == ""
    assert codes == {"000001.SZ", "000002.SZ", "159001.SZ"}


def test_minute_reconcile_degrades_on_shard_failure(monkeypatch):
    """任一分片失败即整段降级为「差集跳过」，绝不拿半份集合算差集。"""
    def boom(*a, **k):
        raise dqc.SourceUnreachable("minute: timeout")

    monkeypatch.setattr(dqc, "axdata_codes_via_shards", boom)
    codes, note = dqc._minute_source_codes(
        {"000001.SZ"}, {"159001.SZ"}, {"000001.SZ"}, {"159001.SZ"}, EXPECTED, "http://fake")
    assert codes is None
    assert "差集跳过" in note


def test_hollow_daily_rows_are_not_counted_as_missing(monkeypatch):
    """axdata daily 对部分 ST/退市股当日只有空壳行（价格全空），TSP 不落行是正确行为。"""
    def fake_query(table, fields, end_date, limit=0, base_url=None, filters=None, **kw):
        rows = []
        for c in filters["ts_code"]:
            if c == "600185.SH":      # 空壳行
                rows.append({"ts_code": c, "open": None, "close": None,
                             "high": None, "low": None, "vol": None})
            else:
                rows.append({"ts_code": c, "open": 1.0, "close": 1.1,
                             "high": 1.2, "low": 0.9, "vol": 100})
        return rows

    monkeypatch.setattr(dqc, "_http_query", fake_query)
    hollow = dqc.axdata_hollow_codes("daily", "ts_code", "trade_date", EXPECTED,
                                     ["600185.SH", "688089.SH"], base_url="http://fake")
    assert hollow == {"600185.SH"}


def test_hollow_codes_helper_survives_unreachable(monkeypatch):
    def boom(*a, **k):
        raise dqc.SourceUnreachable("daily: timeout")

    monkeypatch.setattr(dqc, "_http_query", boom)
    assert dqc.axdata_hollow_codes("daily", "ts_code", "trade_date", EXPECTED,
                                   [], base_url="http://fake") == set()


def test_calendar_stale_accepts_fresher_parquet(tmp_path):
    """CSV 导出件停在 10-30，但 all.parquet 已到 12-31：不得天天误报日历陈旧。"""
    cal = tmp_path / "trading_calendar.csv"
    lines = ["date,is_open,source,updated_at"]
    for d in ("2026-10-28", "2026-10-29", "2026-10-30"):
        lines.append(f"{d},true,eltdx,2026-11-01T11:50:09")
    cal.write_text("\n".join(lines) + "\n", encoding="utf-8")
    today = date(2026, 11, 22)
    assert dqc.calendar_stale(cal, today) is True                    # 只看 CSV → 陈旧
    assert dqc.calendar_stale(cal, today, fresh=date(2026, 11, 20)) is False


def test_calendar_stale_without_fresh_source(tmp_path):
    cal = tmp_path / "trading_calendar.csv"
    cal.write_text("date,is_open\n2026-10-30,true\n", encoding="utf-8")
    assert dqc.calendar_stale(cal, date(2026, 11, 22), fresh=None) is True


def test_repo_known_gaps_stays_parseable():
    """仓内真实 known-gaps.yaml 必须能被标准库子集解析器读全（登记格式别写坏）。"""
    repo_gaps = Path(dqc.__file__).resolve().parents[3] / "docs" / "known-gaps.yaml"
    if not repo_gaps.exists():          # 单元测试环境可能不含仓根
        pytest.skip("known-gaps.yaml 不存在")
    gaps = dqc.read_known_gaps_stdlib(repo_gaps)
    assert len(gaps) >= 10
    for gap in gaps:
        assert gap["id"] and gap.get("table") and gap.get("status")
        # docs/known-gaps.yaml 的硬规则：未销号（非 closed）的缺口必须有
        # until 或 review_by —— 无限期挂 accepted 会掩盖新事故（2026-11-10 教训）
        if str(gap.get("status", "")).strip().lower() == "closed":
            continue
        assert gap.get("until") or gap.get("review_by"), f"{gap['id']} 缺 until/review_by"


def test_axdata_probe_falls_back_when_day_empty(monkeypatch):
    """目标日无数据时向前回溯，定位到实际最新日（20261119）。"""
    fake = FakeAxData({"daily": {"20261119": _daily_rows("20261119", ["000001.SZ"])}})
    monkeypatch.setattr(dqc, "urlopen", fake)
    res = dqc.axdata_probe("daily", ["trade_date"], EXPECTED, base_url="http://fake")
    assert res.latest == "20261119"


def test_axdata_probe_marks_truncated(monkeypatch):
    fake = FakeAxData({"daily": {EXPECTED: _daily_rows(EXPECTED, [f"{i:06d}.SZ" for i in range(5)])}})
    monkeypatch.setattr(dqc, "urlopen", fake)
    res = dqc.axdata_probe("daily", ["trade_date"], EXPECTED, base_url="http://fake", limit=5)
    assert res.truncated is True
    res2 = dqc.axdata_probe("daily", ["trade_date"], EXPECTED, base_url="http://fake", limit=50)
    # limit 变了但 fake 仍回 5 行 → 不截断
    assert res2.truncated is False


def test_source_unreachable_is_raised(monkeypatch):
    def boom(req, timeout=None):
        raise dqc.urllib.error.URLError("refused")
    monkeypatch.setattr(dqc, "urlopen", boom)
    with pytest.raises(dqc.SourceUnreachable):
        dqc.axdata_probe("daily", ["trade_date"], EXPECTED, base_url="http://fake")


# ---------------------------------------------------------------- 纯函数

def test_bucket_symbols():
    out = dqc._bucket_symbols(["000001.SZ", "510300.SH", "159915.SZ", "920982.BJ", "688001.SH"])
    assert out["etf"] == 2          # 510300 / 159915
    assert out["bj"] == 1           # 920982
    assert out["stock"] == 2        # 000001 / 688001
    assert out["other"] == 0


def test_reconcile_minus_sets():
    ax = {"A", "B"}
    tsp = {"B", "C"}
    m_tsp, m_ax = dqc.reconcile(ax, tsp, None)
    assert m_tsp == ["A"]   # 源端有 / TSP 无
    assert m_ax == ["C"]    # TSP 有 / 源端无


def test_reconcile_respects_domain():
    ax = {"000001.SZ", "510300.SH"}
    tsp = {"000001.SZ", "000002.SZ"}
    m_tsp, m_ax = dqc.reconcile(ax, tsp, {"000001.SZ", "000002.SZ"})
    assert m_tsp == []                 # 510300 不在股票域，被剔除
    assert m_ax == ["000002.SZ"]


# ---------------------------------------------------------------- known-gaps（只读）

GAPS_YAML = """\
version: 1
gaps:
  - id: expired-entry
    table: kline_etf_daily
    kind: symbol_regression
    since: "2026-10-30"
    review_by: "2026-11-15"
    status: accepted
    reason: >-
      块标量里的 table: kline_daily 不能被误当成键；
      until: 2026-12-31 也不能。
  - id: active-entry
    table: kline_minute
    kind: coverage
    since: "2026-11-10"
    until: "2026-11-25"
    status: open
"""


def test_known_gaps_snapshot_states_and_readonly(tmp_path):
    p = tmp_path / "known-gaps.yaml"
    p.write_text(GAPS_YAML, encoding="utf-8")
    before = (p.read_bytes(), p.stat().st_mtime_ns)
    gaps = dqc.read_known_gaps_stdlib(p)
    assert {g["id"] for g in gaps} == {"expired-entry", "active-entry"}
    assert gaps[0]["table"] == "kline_etf_daily"       # 块标量未污染
    assert dqc.effective_until(gaps[0]) == date(2026, 11, 15)
    snap = "\n".join(dqc.known_gaps_snapshot(gaps, date(2026, 11, 22)))
    assert "expired-entry" in snap and "已过期" in snap
    assert "active-entry" in snap and "仍生效" in snap
    assert "生效截止=2026-11-25" in snap
    after = (p.read_bytes(), p.stat().st_mtime_ns)
    assert before == after, "known-gaps 快照必须只读"


def test_known_gaps_snapshot_skips_closed_entries(tmp_path):
    """销号（closed）登记只留档，不得再以「已过期」形式挂成常年 P0。"""
    p = tmp_path / "known-gaps.yaml"
    p.write_text(GAPS_YAML + """
  - id: closed-entry
    table: kline_etf_daily
    kind: coverage
    since: "2026-01-21"
    until: "2026-06-30"
    status: closed
""", encoding="utf-8")
    gaps = dqc.read_known_gaps_stdlib(p)
    assert "closed-entry" in {g["id"] for g in gaps}
    snap = "\n".join(dqc.known_gaps_snapshot(gaps, date(2026, 11, 22)))
    assert "closed-entry" not in snap
    assert "expired-entry" in snap and "active-entry" in snap


def test_read_known_gaps_missing_file_returns_empty(tmp_path):
    assert dqc.read_known_gaps_stdlib(tmp_path / "nope.yaml") == []


# ---------------------------------------------------------------- TSP 侧 / 退出码

def test_local_probe_missing_partition(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    res = dqc.local_probe(data_dir, "kline_daily", DAY)
    assert res.exists is False
    assert res.latest is None


def test_kline_etf_minute_is_monitored(monkeypatch, tmp_path):
    """ETF/LOF 分钟K 是独立表，必须纳入体检（缺分区即 P0）。"""
    assert "kline_etf_minute" in dqc.CHECKED_TABLES
    data_dir = _full_data_dir(tmp_path, missing=("kline_etf_minute",))
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    findings = dqc.collect_findings(_config(tmp_path), data_dir, DAY)
    etf_min = [f for f in findings if f.group == "tsp" and "ETF/LOF 分钟K" in f.label]
    assert etf_min and etf_min[0].severity == "P0"


def test_collect_findings_missing_partition_is_p0(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path, missing=("kline_daily",))
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    findings = dqc.collect_findings(_config(tmp_path), data_dir, DAY)
    tsp = {f.label: f for f in findings if f.group == "tsp"}
    assert tsp["TSP 股票日K"].severity == "P0"
    assert any(f.severity == "P0" and f.group == "tsp" for f in findings)


def test_collect_findings_all_ok_has_no_p0(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path)
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    monkeypatch.setattr(dqc, "min_repro_text", lambda *a, **k: "repro")
    findings = dqc.collect_findings(_config(tmp_path), data_dir, DAY)
    daily = [f for f in findings if f.group == "ax" and f.label.startswith("日K线")][0]
    assert daily.latest == EXPECTED
    assert not [f for f in findings if f.severity == "P0"]
    # 三组差集字段必须存在（可为空）
    diff = [f for f in findings if f.group == "diff" and f.label != "代码域不可用"]
    assert {f.label for f in diff} >= {"stock 日K", "ETF/LOF 日K", "分钟K(stock 域)"}


def test_daily_finding_has_bucket_breakdown(monkeypatch, tmp_path):
    """范围要求：daily 混合口径按前缀/后缀分桶计品种数，且报告实际用到。"""
    data_dir = _full_data_dir(tmp_path)
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    findings = dqc.collect_findings(_config(tmp_path), data_dir, DAY)
    daily = [f for f in findings if f.group == "ax" and f.label.startswith("日K线")][0]
    assert "分桶" in daily.detail
    assert "股票 1" in daily.detail        # 000001.SZ
    assert "ETF/LOF 1" in daily.detail     # 510300.SH
    assert "北交所 1" in daily.detail      # 920982.BJ


def test_min_repro_text_sends_no_start_date(monkeypatch):
    """附录里历史 start_date 请求体只作为文本，实际请求绝不含 start_date。"""
    fake = FakeAxData({"daily": {EXPECTED: _daily_rows(EXPECTED, ["000001.SZ"])}})
    monkeypatch.setattr(dqc, "urlopen", fake)
    text = dqc.min_repro_text("http://fake", date(2026, 11, 20))
    assert fake.bodies, "end_date+filters 请求应发出"
    for body in fake.bodies:
        assert "start_date" not in body
        assert "start" not in body
    assert "仅文本记录" in text
    assert "实际返回: 1 行" in text
    assert "本机静态审查未复现" in text


def test_run_exit_code_zero(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path)
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    rc = dqc.run(["--date", "2026-11-22", "--data-dir", str(data_dir),
                  "--logs-dir", str(tmp_path / "logs"), "--axdata-url", "http://fake"])
    assert rc == 0
    out = tmp_path / "logs" / "data_quality_20261122.txt"
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert "无 P0" in text.splitlines()[2] or "无 P0" in text
    assert DL in text


def test_run_exit_code_one_when_daily_lags(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path)
    tables = dict(ALL_AX_TABLES_OK)
    tables["daily"] = {"20261119": _daily_rows("20261119", ["000001.SZ"])}
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(tables))
    rc = dqc.run(["--date", "2026-11-22", "--data-dir", str(data_dir),
                  "--logs-dir", str(tmp_path / "logs"), "--axdata-url", "http://fake",
                  "--no-write"])
    assert rc == 1


def test_run_exit_code_one_when_unreachable(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path)

    def boom(req, timeout=None):
        raise dqc.urllib.error.URLError("refused")
    monkeypatch.setattr(dqc, "urlopen", boom)
    rc = dqc.run(["--date", "2026-11-22", "--data-dir", str(data_dir),
                  "--logs-dir", str(tmp_path / "logs"), "--axdata-url", "http://fake"])
    assert rc == 1
    text = (tmp_path / "logs" / "data_quality_20261122.txt").read_text(encoding="utf-8")
    assert "不可达" in text


def test_run_exit_code_two_on_bad_date(tmp_path):
    rc = dqc.run(["--date", "not-a-date", "--data-dir", str(tmp_path),
                  "--logs-dir", str(tmp_path / "logs"), "--no-write"])
    assert rc == 2


def test_report_contains_repro_disclaimer(monkeypatch, tmp_path):
    data_dir = _full_data_dir(tmp_path)
    monkeypatch.setattr(dqc, "urlopen", FakeAxData(ALL_AX_TABLES_OK))
    findings = dqc.collect_findings(_config(tmp_path), data_dir, DAY)
    text = dqc.render_report(findings, DAY, dqc.min_repro_text("http://fake", DAY))
    assert "start_date" in text
    assert "本机静态审查未复现" in text


def test_latest_trading_day_weekend_and_stale_calendar(tmp_path):
    data_dir = tmp_path / "data"
    _write_calendar(data_dir, date(2026, 11, 20))
    cal = data_dir / "trading_calendar" / "trading_calendar.csv"
    assert dqc.latest_trading_day(cal, DAY) == date(2026, 11, 20)
    assert dqc.calendar_stale(cal, DAY) is False
    # 陈旧日历（只到 2026-10-30）→ 退化为跳过周末的上周五，并标 WARN
    cal.write_text("date,is_open,source,updated_at\n2026-10-30,true,x,0\n", encoding="utf-8")
    assert dqc.latest_trading_day(cal, DAY) == date(2026, 11, 20)
    assert dqc.calendar_stale(cal, DAY) is True
