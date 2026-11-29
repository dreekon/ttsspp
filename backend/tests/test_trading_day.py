"""交易日探针 (trading_day oracle) 与两个消费方接入的测试。

不依赖真实网络: 探测函数 (_probe_fuyao / _probe_tickflow) 全部 monkeypatch。
覆盖: 周末零成本直判、探测链优先级 (fuyao 日历权威, 无开盘缓冲问题)、
tickflow 戳的 OR 语义与开盘缓冲窗、失败/无权限 → None、TTL 缓存、
实时行情门控与分钟增量 gate_reason 的 holiday 分支。
"""

from __future__ import annotations

from datetime import date, datetime, time as dt_time, timezone, timedelta

import pytest

from app.services import trading_day
from app.services.trading_day import is_trading_day, reset_cache

CN = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _clean_cache():
    reset_cache()
    yield
    reset_cache()


@pytest.fixture(autouse=True)
def _neutral_calendar(monkeypatch):
    """默认把本地日历表置为「无资格回答」, 让各用例只测自己要测的那一环。

    不加这层的话每个用例都会打真实 `data/trading_calendar/all.parquet`,
    结论随采集任务跑没跑、今天在不在表里而漂移 —— 这正是
    `trading_calendar` 那篇注释里提醒过的坑。
    """
    monkeypatch.setattr(trading_day, "_probe_calendar", lambda now: None)


def _no_probes(monkeypatch):
    """探测函数替换为爆炸 — 用于验证未被打到。"""
    monkeypatch.setattr(trading_day, "_probe_calendar", lambda now: (_ for _ in ()).throw(AssertionError("不应探测")))
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: (_ for _ in ()).throw(AssertionError("不应探测")))
    monkeypatch.setattr(trading_day, "_probe_tickflow", lambda now: (_ for _ in ()).throw(AssertionError("不应探测")))


# ---- 周末零成本直判 ----

def test_weekend_returns_false_without_probing(monkeypatch):
    sat = datetime(2026, 8, 29, 10, 0, tzinfo=CN)  # 周六
    sun = datetime(2026, 8, 30, 10, 0, tzinfo=CN)  # 周日
    _no_probes(monkeypatch)
    assert is_trading_day(sat) is False
    assert is_trading_day(sun) is False


# ---- 探测链优先级 ----

def test_fuyao_calendar_is_authoritative_even_before_open(monkeypatch):
    """fuyao 日历结论无时段依赖: 开盘缓冲窗内也直接生效。"""
    holiday_mon = datetime(2026, 9, 7, 9, 31, tzinfo=CN)  # 周一 (缓冲窗内)
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: False)
    monkeypatch.setattr(
        trading_day, "_probe_tickflow",
        lambda now: (_ for _ in ()).throw(AssertionError("fuyao 已有结论不应继续探测")),
    )
    assert is_trading_day(holiday_mon) is False


def test_chain_falls_through_to_tickflow_when_fuyao_unknown(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: None)
    monkeypatch.setattr(trading_day, "_probe_tickflow", lambda now: True)
    assert is_trading_day(monday) is True


def test_all_probes_unknown_returns_none(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: None)
    monkeypatch.setattr(trading_day, "_probe_tickflow", lambda now: None)
    assert is_trading_day(monday) is None


def test_concurrent_cold_oracle_requests_share_one_upstream_probe(monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(20)
    calls = []
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)

    def probe(now):
        calls.append(1)
        time.sleep(0.05)
        return False

    monkeypatch.setattr(trading_day, "_probe_fuyao", probe)
    monkeypatch.setattr(trading_day, "_probe_tickflow", lambda now: None)

    def request(_):
        barrier.wait(3)
        return is_trading_day(monday)

    with ThreadPoolExecutor(20) as pool:
        assert list(pool.map(request, range(20))) == [False] * 20
    assert calls == [1]


def test_slow_oracle_followers_degrade_to_unknown_without_duplicate_probes(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    entered, release = threading.Event(), threading.Event()
    calls = []
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)

    def probe(now):
        calls.append(1)
        entered.set()
        assert release.wait(3)
        return False

    monkeypatch.setattr(trading_day, "_probe_fuyao", probe)
    with ThreadPoolExecutor(1) as pool:
        owner = pool.submit(is_trading_day, monday)
        assert entered.wait(1)
        try:
            assert is_trading_day(monday) is None
            assert calls == [1]
        finally:
            release.set()
        assert owner.result(1) is False
    assert is_trading_day(monday) is False


# ---- tickflow 戳语义 ----

def test_tickflow_stale_stamp_before_buffer_is_unknown(monkeypatch):
    """开盘缓冲窗内戳停在昨日: 可能是集合竞价未翻新, 保守判未知。"""
    monday_935 = datetime(2026, 9, 7, 9, 35, tzinfo=CN)
    import app.tickflow.client as tf_client_mod

    class _FakeQuotes:
        def get(self, symbols):
            # 周一 9:35 拉到上周五 15:30 的戳
            return [{"symbol": s, "timestamp": 1787902251001} for s in symbols]

    class _FakeClient:
        quotes = _FakeQuotes()

    monkeypatch.setattr(tf_client_mod, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: None)
    assert trading_day._probe_tickflow(monday_935) is None


def test_tickflow_stale_stamp_after_buffer_is_holiday(monkeypatch):
    monday_1041 = datetime(2026, 9, 7, 10, 41, tzinfo=CN)
    import app.tickflow.client as tf_client_mod

    class _FakeQuotes:
        def get(self, symbols):
            return [{"symbol": s, "timestamp": 1787902251001} for s in symbols]  # 上周五

    class _FakeClient:
        quotes = _FakeQuotes()

    monkeypatch.setattr(tf_client_mod, "get_client", lambda: _FakeClient())
    assert trading_day._probe_tickflow(monday_1041) is False


def test_tickflow_fresh_stamp_is_trading_anytime(monkeypatch):
    """缓冲窗内只要戳是今天就判交易日 (OR 语义, 任一翻新即可)。"""
    monday_920 = datetime(2026, 9, 7, 9, 20, tzinfo=CN)
    import app.tickflow.client as tf_client_mod

    class _FakeQuotes:
        def get(self, symbols):
            # 一只翻新 + 其余停在周五 → max 为今日
            fresh_ms = int(monday_920.timestamp() * 1000)
            return [
                {"symbol": "000001.SZ", "timestamp": fresh_ms},
                {"symbol": "600519.SH", "timestamp": 1787902251001},
            ]

    class _FakeClient:
        quotes = _FakeQuotes()

    monkeypatch.setattr(tf_client_mod, "get_client", lambda: _FakeClient())
    assert trading_day._probe_tickflow(monday_920) is True


def test_tickflow_error_returns_none(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 41, tzinfo=CN)
    import app.tickflow.client as tf_client_mod

    def _boom():
        raise RuntimeError("无实时权限 (free 档)")

    monkeypatch.setattr(tf_client_mod, "get_client", _boom)
    assert trading_day._probe_tickflow(monday) is None


# ---- TTL 缓存 ----

def test_verdict_cached_within_ttl(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"n": 0}

    def _counting_probe(now):
        calls["n"] += 1
        return True

    monkeypatch.setattr(trading_day, "_probe_fuyao", _counting_probe)
    assert is_trading_day(monday) is True
    assert is_trading_day(monday) is True
    assert is_trading_day(monday) is True
    assert calls["n"] == 1  # 命中缓存, 只探一次


def test_unknown_verdict_retries_after_short_ttl(monkeypatch):
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"n": 0}

    def _counting_probe(now):
        calls["n"] += 1
        return None

    monkeypatch.setattr(trading_day, "_probe_fuyao", _counting_probe)
    monkeypatch.setattr(trading_day, "_probe_tickflow", lambda now: None)  # 隔离真实网络
    assert is_trading_day(monday) is None
    # 手动把缓存时间拨回 10 分钟前 (超过 unknown TTL 300s) → 重探
    with trading_day._CACHE_LOCK:
        trading_day._CACHE.probed_at -= 600
    assert is_trading_day(monday) is None
    assert calls["n"] == 2


# ---- 消费方 1: 实时行情门控 ----

def test_quote_service_holiday_gate_blocks_polling(monkeypatch):
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: False)
    assert qs._should_poll_for_phase("morning") is False
    assert qs._should_poll_for_phase("preopen") is False
    # final 定版同样被剔除: 休市日没有需要定版的当日行情
    assert qs._should_poll_for_phase("close_final") is False


def test_quote_service_polls_when_trading_or_unknown(monkeypatch):
    from app.services.quote_service import QuoteService

    qs = QuoteService()
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: True)
    assert qs._should_poll_for_phase("morning") is True
    # 未知 → 维持现状 (周几近似)
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: None)
    assert qs._should_poll_for_phase("morning") is True


# ---- 消费方 2: 分钟增量 gate_reason ----

def _minute_service(monkeypatch):
    from app.services.minute_refresh import MinuteRefreshService

    svc = MinuteRefreshService.__new__(MinuteRefreshService)
    svc._app_state = None
    monkeypatch.setattr(
        "app.services.minute_refresh.preferences.get_minute_refresh_enabled",
        lambda: True,
    )
    monkeypatch.setattr(svc, "capability_ok", lambda: True)
    return svc


def test_minute_refresh_gate_returns_holiday(monkeypatch):
    """周几+时段门控放行 (周一盘中) 但探针判休市 → holiday。"""
    svc = _minute_service(monkeypatch)
    monday_1030 = datetime(2026, 9, 7, 10, 30, tzinfo=CN)
    monkeypatch.setattr(
        "app.services.minute_refresh._in_continuous_session", lambda now=None: True
    )
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: False)
    assert svc._gate_reason() == "holiday"


def test_minute_refresh_gate_passes_when_trading(monkeypatch):
    svc = _minute_service(monkeypatch)
    monkeypatch.setattr(
        "app.services.minute_refresh._in_continuous_session", lambda now=None: True
    )
    monkeypatch.setattr(trading_day, "is_trading_day", lambda now=None: True)
    assert svc._gate_reason() is None


# ---- fuyao 日历解析 ----

def test_fuyao_provider_trading_days_conversion(monkeypatch):
    from app.plugins.fuyao.provider import FuyaoProvider
    from app.plugins.fuyao import provider as fp

    class _CalClient:
        def trading_days(self):
            # 上海零点戳按 provider 的 _ms_of_date 口径构造
            def _midnight_ms(d):
                import calendar
                return (calendar.timegm(d.timetuple()) - 28800) * 1000

            d4, d7 = date(2026, 9, 4), date(2026, 9, 7)
            return [
                {"date": "20260904", "date_ms": _midnight_ms(d4)},
                {"date": "20260907", "date_ms": _midnight_ms(d7)},
            ]

    monkeypatch.setattr(
        fp, "fuyao_client", type("M", (), {"FuyaoClient": lambda **kw: _CalClient()})
    )
    monkeypatch.setattr(fp, "get_api_key", lambda: "test-key")
    days = FuyaoProvider().trading_days()
    assert days == {date(2026, 9, 4), date(2026, 9, 7)}


def test_unknown_verdict_is_cached_within_short_ttl(monkeypatch):
    """未知结论也要按 _TTL_UNKNOWN_S 缓存: 轮询每拍重探会重复打 tickflow 请求。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    calls = {"fuyao": 0, "tickflow": 0}

    def _fuyao(now):
        calls["fuyao"] += 1
        return None

    def _tickflow(now):
        calls["tickflow"] += 1
        return None

    monkeypatch.setattr(trading_day, "_probe_fuyao", _fuyao)
    monkeypatch.setattr(trading_day, "_probe_tickflow", _tickflow)

    assert is_trading_day(monday) is None
    assert is_trading_day(monday) is None
    assert is_trading_day(monday) is None
    assert calls == {"fuyao": 1, "tickflow": 1}


# ---- 本地交易日历表 (探测链第 0 环) ----

def test_calendar_wins_before_fuyao(monkeypatch):
    """日历覆盖范围内直接给答案, 不再问 fuyao (它是猜, 日历是知道)。"""
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    monkeypatch.setattr(trading_day, "_probe_calendar", lambda now: False)
    monkeypatch.setattr(
        trading_day, "_probe_fuyao",
        lambda now: (_ for _ in ()).throw(AssertionError("日历已有结论不应继续探测")),
    )
    assert is_trading_day(monday) is False


def test_calendar_out_of_range_falls_through(monkeypatch):
    """超出日历范围 (未来日期) → None, 继续走 fuyao。"""
    tomorrow = datetime(2026, 11, 4, 10, 0, tzinfo=CN)
    monkeypatch.setattr(trading_day, "_probe_calendar", lambda now: None)
    monkeypatch.setattr(trading_day, "_probe_fuyao", lambda now: True)
    assert is_trading_day(tomorrow) is True


def test_calendar_probe_swallows_error(monkeypatch):
    """日历表损坏/缺失 → None, 不能把探针整个拖挂。"""
    from app.services import trading_calendar

    def _boom(*_a, **_kw):
        raise RuntimeError("parquet corrupted")

    monkeypatch.setattr(trading_calendar, "is_trading_day", _boom)
    assert trading_day._probe_calendar(datetime(2026, 9, 7, 10, 0, tzinfo=CN)) is None


def test_calendar_probe_reads_repo_data_dir():
    """路径必须指向仓库根的 data/, 而不是 backend/data/ 之类的错层。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    assert trading_day._data_dir() == root / "data"
    assert trading_day._data_dir().name == "data"
    # 仓库根目录名随 checkout/worktree 变化（tsp / v043-upgrade），不写死 "tsp"；
    # 关键语义是 data/ 位于仓库根（与 backend/ 同级），而不是 backend/data/。
    assert (root / "backend").is_dir()


# ---- fuyao 日历的「未来日期不在列表」语义 ----

def test_fuyao_future_date_is_unknown_not_holiday(monkeypatch):
    """服务端窗口是 [今日-1年, 今日]: 目标日晚于列表最新日 = 它还没数据, 不是休市。

    判 False 会让 is_trading_day 直接停摆 —— 它只在 None 时才去问下一环 ——
    所以这条必须显式守住。
    """
    class _P:
        @staticmethod
        def trading_days():
            return {date(2026, 9, 3), date(2026, 9, 4)}

    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda name: True)
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _P())
    monday = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    assert trading_day._probe_fuyao(monday) is None


def test_fuyao_holiday_inside_window_is_false(monkeypatch):
    """范围内但不在列表 → 确定休市。"""

    class _P:
        @staticmethod
        def trading_days():
            return {date(2026, 9, 3), date(2026, 9, 7)}

    from app.data_providers import custom as custom_sources

    monkeypatch.setattr(custom_sources, "is_custom_provider", lambda name: True)
    monkeypatch.setattr(custom_sources, "get_provider", lambda name: _P())
    in_list = datetime(2026, 9, 7, 10, 0, tzinfo=CN)
    assert trading_day._probe_fuyao(in_list) is True
    # 9-5 是周六, 探针本身不判周末, 只判「在不在列表」
    not_in_list = datetime(2026, 9, 5, 10, 0, tzinfo=CN)
    assert trading_day._probe_fuyao(not_in_list) is False
