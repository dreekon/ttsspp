"""测试隔离护栏（本地新增，上游基线 78def8bc 无此文件）。

## 为什么存在

2026-11-12 18:25:53，本机 `data/user_data/preferences.json` 被改写成 78 字节的两个键，
`pipeline_pull_etf` 丢失 ⇒ 当晚 19:00 的 ETF 日K 同步整段跳过 ⇒ `kline_etf_daily`
缺 2026-11-12 分区。当晚没有任何 settings 写入日志，`save()` 又是 merge-write 不删键，
所以一度查不出是谁改的。

2026-11-12 23:15 复现并定位到完整链条：

1. `tests/test_quote_demand.py::test_partial_quotes_merge_both_raw_and_enriched_instead_of_replacing`
   第 120 行 `del service._process_full_market_records` 删掉的是**实例属性**（`market` fixture
   里 patch 上去的），而不是类方法；
2. 该用例结束时 pytest 的 `monkeypatch.undo()` 按逆序 `delattr(service, "_process_full_market_records")`，
   抛 `AttributeError`，undo 循环在**半途中断**；
3. 于是同一 fixture 更早 patch 的 `preferences.load` **没有被还原**，泄漏到后续测试文件；
4. `test_quote_service_boot_check.py::test_logs_and_does_not_start_when_tier_disallows`
   只 patch 了 `get_realtime_quotes_enabled`、没 patch `save`；它调用 `boot_check()`，
   档位为 none 时走 `_save_enabled(False)` → 真实的 `preferences.save()`
   → `current = load()` 拿到**上一步泄漏的假字典** `{"realtime_data_provider": "tickflow"}`
   → 合并 `{"realtime_quotes_enabled": False}` → 整体覆盖真实文件，两个键，78 字节。

即：**不是业务代码写坏了配置，是测试之间互相污染 + 测试直接写生产 data_dir。**

## 这里做什么

只做一件事：把测试进程里的 `preferences` 写入重定向到临时目录，任何用例都不可能再写坏
`data/user_data/preferences.json`。不改任何被测代码，不做 autouse 的行为补丁。

注意这**不**修复上面第 1、2 步的泄漏本身（那是上游测试文件的问题，按「不动上游」原则
不直接改），只保证泄漏发生时的后果不再是数据损坏。

泄漏本身记录在 `docs/secondary-development-changelog.md` §54.5（上游修复建议）——
**不要**登记到 `docs/known-gaps.yaml`：那份清单喂给 `data_integrity` / `daily_health`
的数据体检，混进测试问题会让体检结果失真。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

# 会话开始时捕获的「真实」preferences.json 路径。上游测试可能泄漏
# `settings.data_dir` 补丁到后续用例；守卫必须盯住真正的生产配置文件，
# 而不是被上一个用例改过的 settings.data_dir（否则会误报 tmp 文件被改写）。
_REAL_PREFS_PATH: Path | None = None


@pytest.fixture(autouse=True, scope="session")
def _isolate_preferences_writes(tmp_path_factory):
    """把 preferences 的落盘目标钉到临时目录，避免测试写坏真实配置。"""
    from app.config import settings
    from app.services import preferences

    global _REAL_PREFS_PATH
    sandbox = tmp_path_factory.mktemp("prefs-isolation")
    real_data_dir = Path(settings.data_dir).resolve()
    _REAL_PREFS_PATH = real_data_dir / "user_data" / "preferences.json"
    real_path = preferences._path

    def _sandboxed_path() -> Path:
        # 用例显式把 data_dir 指到 tmp_path 时（如 test_quote_demand 的 last_fetch 用例、
        # test_config_store_atomic_write 全套），尊重它自己的隔离，不要二次重定向。
        # 注意：这里**不能**调 real_path()，因为它自己会 mkdir，会掩盖「目录不存在」。
        try:
            current = Path(settings.data_dir).resolve()
        except Exception:  # noqa: BLE001
            current = real_data_dir
        if current != real_data_dir:
            p = current / "user_data" / "preferences.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        p = sandbox / "user_data" / "preferences.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    preferences._path = _sandboxed_path
    preferences._invalidate_cache()
    yield
    preferences._path = real_path
    preferences._invalidate_cache()
    settings.data_dir = real_data_dir


@pytest.fixture(autouse=True)
def _restore_preferences_module_api():
    """每个用例结束后还原 `preferences` 模块的公开函数。

    上游 `test_quote_demand.py::test_partial_quotes_merge_both_raw_and_enriched_instead_of_replacing`
    的 `del service._process_full_market_records` 会让 pytest 的 `monkeypatch.undo()`
    在 teardown 抛 `AttributeError` 并**半途中断**，同一 fixture 早先 patch 的
    `preferences.load` 因此不被还原，泄漏到后续测试文件（详见本文件顶部的复现记录）。

    这里按用例快照/还原，把泄漏的传播面收敛到「只影响出事的那个用例」。
    这是补偿措施，不是修复——修复要改上游测试文件，按「不动上游」原则只登记不改。
    """
    from app.services import preferences

    snapshot = {name: getattr(preferences, name, None)
                for name in ("load", "save", "atomic_write_text")}
    yield
    for name, value in snapshot.items():
        if value is not None:
            setattr(preferences, name, value)


@pytest.fixture(autouse=True)
def _guard_real_preferences_untouched():
    """每个用例前后校验真实 preferences.json 的指纹，被改动就直接失败。"""
    from app.config import settings

    real = _REAL_PREFS_PATH or (Path(settings.data_dir) / "user_data" / "preferences.json")

    def fingerprint() -> tuple[int, int] | None:
        try:
            st = real.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    before = fingerprint()
    yield
    after = fingerprint()
    if before != after and os.environ.get("ALLOW_REAL_PREFS_WRITE") != "1":
        pytest.fail(
            f"用例改写了真实 preferences.json（{before} → {after}）。"
            "测试必须用 monkeypatch.setattr('app.config.settings.data_dir', tmp_path) "
            "或直接 patch preferences.save；确认要写时设 ALLOW_REAL_PREFS_WRITE=1。"
        )
