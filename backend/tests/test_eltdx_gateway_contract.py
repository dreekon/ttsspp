# -*- coding: utf-8 -*-
"""eltdx 网关的契约测试 —— 全部离线，不打通达信、不启 HTTP 服务。

测的是「网关把 eltdx 的原始字段翻译成 TSP 契约」这一段，这是最容易出错、
也最容易被上游 eltdx 版本升级悄悄改坏的地方：

- 代码格式 `sh600519` → `600519.SH`（TSP 全站只认后者）
- `limit_type` 整数 → 语义标签（0/1/3 是实测值，不是文档值）
- NaN / None 统一成 None（polars 写 parquet 时两者行为不同）
- 市场情绪的 summary 键 N002~N014 → 具名列
- 2019-10-28 之前没有 summary，必须 404 而不是 502

不测的部分：FastAPI 路由（用 TestClient 会拉起 uvicorn 的事件循环，收益低）、
真实 eltdx 调用（网络依赖，放 scripts/trading 里手工验）。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_GW_PATH = ROOT / "scripts" / "ops" / "eltdx_gateway.py"


def _load_gateway():
    """按路径加载网关模块 —— 它不在 backend 包里，不是可 import 的包成员。"""
    spec = importlib.util.spec_from_file_location("eltdx_gateway_under_test", _GW_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 文件缺失
        pytest.skip(f"gateway 模块不存在: {_GW_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


gw = _load_gateway()


@pytest.fixture(autouse=True)
def _isolate_raw_snapshots(tmp_path, monkeypatch):
    """快照默认写 data/eltdx_raw/；测试一律改到 tmp，避免污染真实目录。"""
    monkeypatch.setenv(gw.RAW_SNAPSHOT_ENV, str(tmp_path / "eltdx_raw"))


# ── 代码格式归一 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "market,code,expected",
    [
        ("sh", "600519", "600519.SH"),
        ("sz", "000001", "000001.SZ"),
        ("bj", "920000", "920000.BJ"),
        ("SH", "600519", "600519.SH"),  # 大小写不敏感
        (None, "600519", "600519.SH"),  # 无 market 时按首位数字兜底
        (None, "000001", "000001.SZ"),
        (None, "830799", "830799.BJ"),  # 4/8 开头归北交所
        (None, "430047", "430047.BJ"),
    ],
)
def test_to_tspsymbol(market, code, expected):
    assert gw.to_tspsymbol(market, code) == expected


def test_to_tspsymbol_rejects_empty_code():
    assert gw.to_tspsymbol("sh", None) is None
    assert gw.to_tspsymbol("sh", "") is None


@pytest.mark.parametrize(
    "full_code,expected",
    [
        ("sh600519", "600519.SH"),
        ("sz000001", "000001.SZ"),
        ("bj920000", "920000.BJ"),
        ("600519.SH", "600519.SH"),
        (None, None),
    ],
)
def test_full_code_to_tspsymbol(full_code, expected):
    assert gw.full_code_to_tspsymbol(full_code) == expected


# ── 数值清洗 ──────────────────────────────────────────────────────────────


def test_num_turns_nan_into_none():
    """eltdx 用 NaN 表示「没有这个数」，polars 对 NaN 和 None 的处理不同，
    必须在网关这一层就统一成 None，否则前端会看到 nan。"""
    assert gw._num(float("nan")) is None
    assert gw._num(None) is None
    assert gw._num("") is None
    assert gw._num("abc") is None
    assert gw._num(0) == 0.0
    assert gw._num("12.5") == 12.5


def test_str_strips_and_nulls_blank():
    assert gw._str(" 个股调整 ") == "个股调整"
    assert gw._str("") is None
    assert gw._str("   ") is None
    assert gw._str(None) is None


# ── limit_type 语义映射 ───────────────────────────────────────────────────


def test_limit_type_labels_match_measured_values():
    """实测值（不是文档值）：0=跌停 / 1=涨停 / 3=炸板。
    2026-10-30 单日 161 行核对：0→82 行、1→47 行、3→32 行。"""
    assert gw.LIMIT_TYPE_LABELS == {0: "limit_down", 1: "limit_up", 3: "broken"}


class _FakeRow:
    """最小化的 LimitBoardLadderRow 替身，只带 _row_to_dict 会读的属性。"""

    def __init__(self, **kw):
        self.market = kw.get("market", "sh")
        self.code = kw.get("code", "600519")
        self.name = kw.get("name", "贵州茅台")
        self.limit_type = kw.get("limit_type", 1)
        self.limit_reason = kw.get("limit_reason", "三季报大增")
        self.limit_reason_extra = kw.get("limit_reason_extra", None)
        self.industry = kw.get("industry", "白酒")
        self.seal_amount = kw.get("seal_amount", 1.0e8)
        self.limit_time = kw.get("limit_time", "09:31:00")
        self.broken_count = kw.get("broken_count", 0)
        self.board_level = kw.get("board_level", 2)
        self.highest_board_level = kw.get("highest_board_level", 5)
        self.consecutive_limit_days = kw.get("consecutive_limit_days", 2)
        self.success_rate = kw.get("success_rate", None)


def test_row_to_dict_maps_all_contract_fields():
    day = date(2026, 10, 30)
    row = gw.EltdxSource._row_to_dict(_FakeRow(), day)

    # TSP 侧 symbol 是硬要求，必须已经归一
    assert row["symbol"] == "600519.SH"
    assert row["date"] == "2026-10-30"
    assert row["limit_type"] == "limit_up"
    assert row["limit_reason"] == "三季报大增"
    # 字段集合就是 config.json 里声明的那些，多一个少一个都要在这里反映出来
    assert set(row) == {
        "symbol", "date", "name", "limit_type", "limit_reason",
        "limit_reason_extra", "industry", "seal_amount", "limit_time",
        "broken_count", "board_level", "highest_board_level",
        "consecutive_limit_days", "success_rate",
    }


def test_row_to_dict_unknown_limit_type_is_not_dropped():
    """上游若新增第 4 种 limit_type，宁可留成 unknown_<n> 让人看见，
    也不要静默丢行 —— 丢行会让当天的涨停统计凭空少一截。"""
    row = gw.EltdxSource._row_to_dict(_FakeRow(limit_type=7), date(2026, 10, 30))
    assert row["limit_type"] == "unknown_7"


def test_row_to_dict_nan_becomes_none():
    row = gw.EltdxSource._row_to_dict(
        _FakeRow(success_rate=float("nan"), board_level=float("nan")),
        date(2026, 10, 30),
    )
    assert row["success_rate"] is None
    assert row["board_level"] is None


# ── 权威涨跌停价映射 ──────────────────────────────────────────────────────


class _FakeLimitRow:
    def __init__(self, **kw):
        self.full_code = kw.get("full_code", "sh600519")
        self.name = kw.get("name", "贵州茅台")
        self.pre_close = kw.get("pre_close", 100.0)
        self.limit_up_price = kw.get("limit_up_price", 110.0)
        self.limit_down_price = kw.get("limit_down_price", 90.0)
        self.limit_ratio_pct = kw.get("limit_ratio_pct", 10.0)
        self.limit_rule = kw.get("limit_rule", "main_board")
        self.limit_status = kw.get("limit_status", "normal")
        self.pre_close_source = kw.get("pre_close_source", "kline_unadjusted")


def test_price_limit_row_maps_contract_fields():
    row = gw.EltdxSource._price_limit_row(_FakeLimitRow(), date(2026, 11, 6))

    assert row["symbol"] == "600519.SH"
    assert row["date"] == "2026-11-06"
    assert row["pre_close"] == 100.0
    assert row["limit_up"] == 110.0
    assert row["limit_down"] == 90.0
    assert row["limit_ratio_pct"] == 10.0
    assert row["limit_rule"] == "main_board"


def test_price_limits_uses_helper_and_drops_unmappable_rows():
    class _Helpers:
        def __init__(self):
            self.calls = []

        def daily_price_limits(self, codes, *, trade_date):
            self.calls.append((codes, trade_date))
            return type(
                "Table",
                (),
                {
                    "rows": [
                        _FakeLimitRow(),
                        _FakeLimitRow(full_code=None),
                    ]
                },
            )()

    src = gw.EltdxSource()
    fake = type("Client", (), {"helpers": _Helpers()})()
    src._client = fake

    rows = src.price_limits(date(2026, 11, 6), ["sh600519"])

    assert [row["symbol"] for row in rows] == ["600519.SH"]
    assert fake.helpers.calls == [(["sh600519"], date(2026, 11, 6))]


# ── codes 分批护栏 ────────────────────────────────────────────────────────


def test_parse_requested_codes_splits_and_strips():
    assert gw.parse_requested_codes(" sh600519 , sz000001 ,,") == ["sh600519", "sz000001"]


@pytest.mark.parametrize("raw", [None, "", " , "])
def test_parse_requested_codes_requires_codes(raw):
    """省略 codes 会退化成全市场单请求，把网关共享锁占住数分钟（实测）。"""
    with pytest.raises(ValueError, match="codes 必填"):
        gw.parse_requested_codes(raw)


def test_parse_requested_codes_rejects_oversized_batch():
    with pytest.raises(ValueError, match="请分批"):
        gw.parse_requested_codes("600000.SH", max_codes=0)


def test_parse_requested_codes_accepts_exactly_max():
    raw = ",".join(f"{i:06d}.SH" for i in range(3))
    assert len(gw.parse_requested_codes(raw, max_codes=3)) == 3


# ── 市场情绪 summary 映射 ─────────────────────────────────────────────────


_SUMMARY = {
    "t001": "2026-10-30",
    "N001": "2026-10-30",
    "N002": 893,
    "N003": 4602,
    "N004": 76,
    "N005": 49,
    "N006": 86,
    "N007": 1687733403648,
    "N008": 1570713763840,
    "N009": "机器人概念",
    "N010": 7,
    "N011": "商业航天",
    "N012": 6,
    "N013": "新零售",
    "N014": 8,
}


def _source_with_summary(summary):
    src = gw.EltdxSource()
    src.limit_board = lambda day: ([], summary)  # type: ignore[assignment]
    return src


def test_market_mood_maps_summary_keys():
    """口径实测（2026-11-05，54 日全市场判定）：
    N005=收盘涨停、N006=收盘跌停；N004 语义未证实不落库；
    炸板只能由明细行派生（summary 无此字段）。"""
    src = _source_with_summary(_SUMMARY)
    row = src.market_mood(date(2026, 10, 30))

    assert row["date"] == "2026-10-30"
    assert row["up"] == 893
    assert row["down"] == 4602
    assert row["limit_up"] == 49
    assert row["limit_down"] == 86
    assert row["broken"] == 0  # 明细为空时炸板为 0，绝不能回退到 N004
    assert row["hot1"] == "机器人概念"
    assert row["hot1_count"] == 7
    assert row["hot2"] == "商业航天"
    assert row["hot3"] == "新零售"
    assert row["hot3_count"] == 8


def test_market_mood_derives_broken_from_detail_rows():
    """炸板 = 明细里 limit_type=='broken' 的行数；summary 的 N004/N005/N006 都不参与。"""
    src = gw.EltdxSource()
    rows = [
        {"limit_type": "limit_up"}, {"limit_type": "limit_up"},
        {"limit_type": "broken"}, {"limit_type": "broken"}, {"limit_type": "broken"},
        {"limit_type": "limit_down"},
    ]
    src.limit_board = lambda day: (rows, _SUMMARY)  # type: ignore[assignment]
    row = src.market_mood(date(2026, 10, 30))
    assert row["broken"] == 3
    assert row["limit_up"] == 49 and row["limit_down"] == 86


def test_market_mood_rejects_dates_before_coverage():
    """2019-10-28 之前通达信没有这份汇总。必须抛 OutOfRangeError
    （HTTP 层翻成 404）而不是 502 —— 502 会让回补器误以为服务坏了去重试。"""
    src = _source_with_summary(None)
    with pytest.raises(gw.OutOfRangeError):
        src.market_mood(date(2019, 10, 25))
    # 边界当天是有的
    src2 = _source_with_summary(_SUMMARY)
    assert src2.market_mood(gw.MOOD_EARLIEST)["date"] == "2019-10-28"


def test_market_mood_raises_when_summary_empty_in_range():
    """覆盖区间内若突然没数据（比如某天停市），报 RuntimeError 走 502，
    这是真异常，值得重试。"""
    src = _source_with_summary(None)
    with pytest.raises(RuntimeError):
        src.market_mood(date(2026, 10, 30))


# ── raw summary 快照（M11） ───────────────────────────────────────────────


def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_market_mood_snapshots_raw_summary_and_derived(tmp_path):
    """落盘同时留原始 summary + fetched_at：N004 不落库但必须留档，
    否则事后无法复核「上游给的是什么、我们取了哪几个键」。"""
    src = _source_with_summary(_SUMMARY)
    row = src.market_mood(date(2026, 10, 30))

    path = tmp_path / "eltdx_raw" / "market_mood" / "2026-10-30.jsonl"
    records = _read_jsonl(path)
    assert len(records) == 1
    rec = records[0]
    assert rec["kind"] == "market_mood"
    assert rec["date"] == "2026-10-30"
    assert rec["fetched_at"].endswith("+08:00")  # 北京时间，不随机器时区漂
    assert rec["raw_summary"]["N005"] == 49
    assert rec["raw_summary"]["N004"] == 76  # 不落库的键也原样保留
    assert rec["derived"] == row


def test_same_day_repeat_keeps_both_snapshots(tmp_path):
    """2026-11-05 实测：同日两次调用 N010/N012/N014 = 34/16/34 与 17/8/17。
    只保留最后一次就永远判断不了哪次对，所以必须追加而不是覆盖。"""
    first = {**_SUMMARY, "N010": 34, "N012": 16, "N014": 34}
    second = {**_SUMMARY, "N010": 17, "N012": 8, "N014": 17}
    _source_with_summary(first).market_mood(date(2026, 10, 30))
    _source_with_summary(second).market_mood(date(2026, 10, 30))

    records = _read_jsonl(tmp_path / "eltdx_raw" / "market_mood" / "2026-10-30.jsonl")
    assert [r["raw_summary"]["N010"] for r in records] == [34, 17]
    assert [r["derived"]["hot1_count"] for r in records] == [34, 17]


def test_limit_board_snapshot_keeps_summary(tmp_path):
    """`/limit-board` 只返回明细行；汇总值不落快照的话，这条链路的上游抖动完全不可见。"""
    gw.snapshot_raw("limit_board", date(2026, 10, 30), summary=_SUMMARY, rows_count=161)

    records = _read_jsonl(tmp_path / "eltdx_raw" / "limit_board" / "2026-10-30.jsonl")
    assert records[0]["rows"] == 161
    assert records[0]["raw_summary"]["N006"] == 86
    assert records[0]["derived"] is None


def test_snapshot_without_summary_is_noop(tmp_path):
    assert gw.snapshot_raw("limit_board", date(2026, 10, 30), summary=None) is None
    assert not (tmp_path / "eltdx_raw").exists()


def test_snapshot_write_failure_does_not_break_landing(tmp_path, monkeypatch):
    """磁盘满/只读时只能少一份快照，不能把取数搞挂。"""
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(gw.RAW_SNAPSHOT_ENV, str(blocker))

    assert _source_with_summary(_SUMMARY).market_mood(date(2026, 10, 30))["limit_up"] == 49


# ── 日期解析 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["20261030", "2026-10-30"])
def test_parse_day_accepts_both_formats(raw):
    assert gw.parse_day(raw, required=True) == date(2026, 10, 30)


def test_parse_day_requires_date():
    """单日必填是防污染的核心：区间端点会让历史回补把当天数据写进历史分区，
    且 _assert_rows_date_if_dated 不报错。"""
    with pytest.raises(ValueError):
        gw.parse_day(None, required=True)
    assert gw.parse_day(None, required=False) is None


def test_parse_day_rejects_garbage():
    with pytest.raises(ValueError):
        gw.parse_day("30/10/2026", required=True)
