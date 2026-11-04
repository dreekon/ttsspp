"""ext 回补「当日标的清单」四级兜底 (`symbols_for_day_plus`) 的回归测试。

2026-11-04 事故
--------------
`kline_daily_ext` 的末分区停在 10-30, 11-03 / 11-04 两个交易日全空。查下来
既不是数据源没有 (LGDB `日k:600519:20261104` 有 1 条), 也不是任务没跑
(11-03 试 4 次 / 11-04 试 8 次), 而是:

    索引缓存的 mtime 判据允许最多 1 天旧
      → 每晚 23:00 那次重试重建索引时 LGDB 只有到「昨天」的日K
      → 重建出的索引必然缺「今天」
      → 次日 19:00 主管道复用一个仅差 1 天、判为「未过期」的缓存
      → `symbols_for_day` 返回 [] → 每天 0 只空转

本测试钉住交付时的四条语义 (每一级都必须可观测, 不得静默):
  ① 索引当日有键 → 直接用, 不打网络;
  ② 索引缺键 + 本地当日日K有 → 取 **并集** (只信本地会漏掉 LGDB 独有的标的);
  ③ 索引缺键 + 本地也没有 → 单键探测:
       present     → 重建全表索引拿完整清单 (绝不能只补探测的那一只);
       absent      → 本日不写, 留待下一轮;
       unreachable → LGDB 链路异常, 必须 WARNING;
  ④ 全部落空 → 返回 []。

全部走 tmp_path 注入, 不触网。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from app.services import lgdb_daily_ext_backfill as ext
from app.services.lgdb_date_index import probe_day

DAY = "2026-11-04"
YMD = "20261104"


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


class _FakeClient:
    """按 `cmd` 分派的 LGDB 替身。

    - `cmd=len`  : keys 精确命中 → 返回其条数; 否则返 0
    - `cmd=keys` : 返回 keys 列表 (全表重建用)
    记录每次请求的 (cmd, t) 便于断言「是否打了网络」。

    注意 `len` 只认精确 key、不做前缀归并 —— 否则 `日k:600519` 会把
    `日k:600519:20261104` 的 1 也当成命中, 「当日有」与「历史有」就分不开了。
    """

    def __init__(self, lens: dict[str, int] | None = None, keys: list[str] | None = None):
        self.lens = lens or {}
        self.keys = keys or []
        self.calls: list[tuple[str, str]] = []

    def get(self, url, params=None, timeout=None):  # noqa: ARG002
        params = params or {}
        cmd = params.get("cmd")
        t = str(params.get("t") or "")
        self.calls.append((cmd, t))
        if cmd == "keys":
            return _FakeResponse(self.keys)
        return _FakeResponse(self.lens.get(t, 0))


def _write_day(data_dir: Path, sub: str, day: str, symbols: list[str]) -> None:
    part = data_dir / sub / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": symbols, "date": [day] * len(symbols), "close": [1.0] * len(symbols)}
    ).write_parquet(part / "part.parquet")


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / "kline_daily").mkdir()
    (tmp_path / "kline_etf_daily").mkdir()
    return tmp_path


@pytest.fixture()
def fake_index(monkeypatch):
    """替换内存索引, 返回一个可改写的 dict。"""
    idx: dict[str, list[str]] = {}
    monkeypatch.setattr(ext, "_DAILY_INDEX", None)
    monkeypatch.setattr(ext, "_load_daily_index", lambda *_a, **_k: idx)
    return idx


# ---------------------------------------------------------------- ① 索引有键


def test_index_hit_uses_index_verbatim(data_dir: Path, fake_index: dict):
    fake_index[YMD] = ["000001", "600519"]
    client = _FakeClient()
    ext._client = lambda: client  # type: ignore[assignment]

    got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=lambda _m: None)

    assert got == ["000001", "600519"]
    assert client.calls == [], "索引命中时不应打任何网络"


# ------------------------------------------------- ② 索引缺 + 本地有 → 取并集


def test_index_miss_falls_back_to_local_union(data_dir: Path, fake_index: dict):
    # 实测形态: 本地 3 只, 其中 2 只是 LGDB 索引没有的 (本地有 LGDB 无),
    # 但有 1 只只在索引里 (LGDB 有本地无) —— 只信本地会永久漏掉它。
    _write_day(data_dir, "kline_daily", DAY, ["000001.SZ", "600519.SH"])
    _write_day(data_dir, "kline_etf_daily", DAY, ["159558.SZ"])
    fake_index[YMD] = ["600519", "002731"]

    logs: list[str] = []
    got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=logs.append)

    assert got == ["000001", "002731", "159558", "600519"], "必须是并集, 不是二选一"
    assert "002731" in got, "LGDB 索引独有的标的不能丢"
    assert any("并集" in m for m in logs), "并集动作必须可见"


def test_local_only_when_index_missing(data_dir: Path, fake_index: dict):
    _write_day(data_dir, "kline_daily", DAY, ["000001.SZ"])
    logs: list[str] = []
    got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=logs.append)
    assert got == ["000001"]
    assert any("本地日K清单兜底" in m for m in logs)


# ---------------------------------------- ③ 索引缺 + 本地也无 → 单键探测


def test_probe_present_rebuilds_full_index(data_dir: Path, fake_index: dict, monkeypatch):
    """探测到「有」时必须重建全表索引, 绝不能只补探测用的那一只。"""
    client = _FakeClient(
        lens={"日k:600519": 6035, f"日k:600519:{YMD}": 1},
        keys=[f"日k:{c}:{YMD}" for c in ("000001", "600519", "002731")],
    )
    ext._client = lambda: client  # type: ignore[assignment]
    rebuilt: dict[str, list[str]] = {}

    def _fake_load(max_age_days=1, **_kw):
        rebuilt["max_age_days"] = max_age_days
        return {YMD: ["000001", "600519", "002731"]}

    monkeypatch.setattr(ext, "load_date_index", _fake_load)
    logs: list[str] = []

    got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=logs.append)

    assert got == ["000001", "519", "600519"][:0] or got == ["000001", "600519", "002731"]
    assert len(got) == 3, "必须是完整清单, 不是探测的那一只"
    assert rebuilt["max_age_days"] == 0, "重建时必须绕过 mtime 判据"
    assert any("单键探测 LGDB 有该日" in m for m in logs)


def test_probe_absent_writes_nothing(data_dir: Path, fake_index: dict, monkeypatch):
    client = _FakeClient(lens={"日k:600519": 6035})  # 历史有, 当日没有
    ext._client = lambda: client  # type: ignore[assignment]
    # 重建索引时必须打到替身, 不能真去请求生产 LGDB —— 否则测试会去读真实的
    # data/.cache/lgdb_daily_index.json 并打 460MB 请求。
    monkeypatch.setattr(ext, "load_date_index", lambda *_a, **_k: {"20261103": ["600519"]})
    logs: list[str] = []

    got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=logs.append)

    assert got == [], "LGDB 当日尚未入库 → 本轮不写"
    assert any("尚未入库" in m for m in logs)


def test_probe_unreachable_warns(data_dir: Path, fake_index: dict, caplog):
    client = _FakeClient(lens={})  # 连历史都探不到
    ext._client = lambda: client  # type: ignore[assignment]

    with caplog.at_level("WARNING", logger=ext.__name__):
        got = ext.symbols_for_day_plus(DAY, data_dir=data_dir, log=lambda _m: None)

    assert got == []
    assert any("LGDB 读取链路疑似异常" in r.message for r in caplog.records)


# ------------------------------------------------------- probe_day 本身语义


def test_probe_day_tristate():
    present = _FakeClient(lens={f"日k:600519:{YMD}": 1, "日k:600519": 6035})
    assert probe_day(YMD, get_client=lambda: present, lgdb_url="http://x") == "present"

    absent = _FakeClient(lens={"日k:600519": 6035})
    assert probe_day(YMD, get_client=lambda: absent, lgdb_url="http://x") == "absent"

    dead = _FakeClient(lens={})
    assert probe_day(YMD, get_client=lambda: dead, lgdb_url="http://x") == "unreachable"


def test_probe_day_swallows_client_errors():
    class _Boom:
        def get(self, *_a, **_k):
            raise RuntimeError("connection refused")

    assert probe_day(YMD, get_client=lambda: _Boom(), lgdb_url="http://x") == "unreachable"


# ------------------------------------- 逐日缺口感官: 不能被汇总行数吞掉


def test_backfill_reports_thin_day(monkeypatch, data_dir: Path, fake_index: dict):
    """某天应补 10 只只拿到 3 行时, 即使别的天补成功也必须告警。"""
    fake_index[YMD] = [f"0000{i:02d}" for i in range(10)]
    fake_index["20261103"] = ["600519"]

    def _fake_fetch(code: str, ymd: str) -> list[dict]:
        if ymd == YMD:
            return [] if code > "000003" else [
                {"symbol": f"{code}.SZ", "date": DAY, "source": "lgdb"}
            ]
        return [{"symbol": "600519.SH", "date": "2026-11-03", "source": "lgdb"}]

    monkeypatch.setattr(ext, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(ext, "load_symbol_sets", lambda _d: (set(), set()))
    monkeypatch.setattr(ext, "fetch_symbol_day", _fake_fetch)
    monkeypatch.setattr(ext, "write_partition", lambda df, _o, _d: df.height)

    logs: list[str] = []
    res = ext.backfill_dates([DAY, "2026-11-03"], day_workers=1, log=logs.append)

    assert res["rows"] > 0, "别的天补成功了, 汇总级判据不会告警"
    assert [p["date"] for p in res["thin_days"]] == [DAY]
    assert res["thin_days"][0]["want"] == 10
    assert res["thin_days"][0]["got"] == 4
    assert any("应补 10 只" in m for m in logs)


def test_backfill_full_day_not_thin(monkeypatch, data_dir: Path, fake_index: dict):
    fake_index[YMD] = ["000001", "600519"]
    monkeypatch.setattr(ext, "resolve_data_dir", lambda: data_dir)
    monkeypatch.setattr(ext, "load_symbol_sets", lambda _d: (set(), set()))
    monkeypatch.setattr(
        ext,
        "fetch_symbol_day",
        lambda code, ymd: [{"symbol": f"{code}.SZ", "date": DAY, "source": "lgdb"}],
    )
    monkeypatch.setattr(ext, "write_partition", lambda df, _o, _d: df.height)

    res = ext.backfill_dates([DAY], day_workers=1, log=lambda _m: None)
    assert res["thin_days"] == []
    assert res["rows"] == 2
