"""`fund_nav_source` 偏好 + `_load_navs()` 分派契约。

默认走 AxData；AxData 为空/失败必须回退旧路径，不能让溢价页整列 null。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.api import s10_premium
from app.services import preferences


@pytest.fixture
def pref_dir(tmp_path: Path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.setattr(preferences, "_cache_sig", None)
    monkeypatch.setattr(s10_premium, "_NAV_CACHE", {})
    monkeypatch.setattr(s10_premium, "_NAV_CACHE_TS", 0.0)
    return tmp_path


def test_default_is_axdata(pref_dir):
    assert preferences.get_fund_nav_source() == "axdata"


def test_accepts_local_and_lgdb_for_rollback(pref_dir):
    preferences.save({"fund_nav_source": "local"})
    assert preferences.get_fund_nav_source() == "local"
    preferences.save({"fund_nav_source": "lgdb"})
    assert preferences.get_fund_nav_source() == "lgdb"


def test_rejects_unknown_value(pref_dir):
    preferences.save({"fund_nav_source": "bogus"})
    assert preferences.get_fund_nav_source() == "axdata"


def _nav(date_text: str, nav_value: float) -> dict[str, dict]:
    return {"159915": {"date": date_text, "nav": nav_value, "acc_nav": None, "src": "test"}}


def test_load_navs_prefers_axdata(pref_dir, monkeypatch):
    monkeypatch.setattr(s10_premium, "_load_navs_axdata", lambda: _nav("2026-11-10", 2.51))
    monkeypatch.setattr(s10_premium, "_load_navs_local", lambda: _nav("2026-11-05", 2.40))
    monkeypatch.setattr(s10_premium, "_load_navs_lgdb", lambda: {})

    out = s10_premium._load_navs()

    assert out["159915"]["nav"] == 2.51


def test_load_navs_falls_back_to_local_when_axdata_empty(pref_dir, monkeypatch):
    monkeypatch.setattr(s10_premium, "_load_navs_axdata", lambda: {})
    monkeypatch.setattr(s10_premium, "_load_navs_local", lambda: _nav("2026-11-05", 2.40))
    monkeypatch.setattr(s10_premium, "_load_navs_lgdb", lambda: {})

    out = s10_premium._load_navs()

    assert out["159915"]["nav"] == 2.40


def test_load_navs_falls_back_to_lgdb_when_both_empty(pref_dir, monkeypatch):
    monkeypatch.setattr(s10_premium, "_load_navs_axdata", lambda: {})
    monkeypatch.setattr(s10_premium, "_load_navs_local", lambda: {})
    monkeypatch.setattr(s10_premium, "_load_navs_lgdb", lambda: _nav("2026-11-04", 2.30))

    out = s10_premium._load_navs()

    assert out["159915"]["nav"] == 2.30


def test_load_navs_respects_lgdb_preference(pref_dir, monkeypatch):
    preferences.save({"fund_nav_source": "lgdb"})
    monkeypatch.setattr(s10_premium, "_load_navs_axdata", lambda: _nav("2026-11-10", 2.51))
    monkeypatch.setattr(s10_premium, "_load_navs_local", lambda: _nav("2026-11-05", 2.40))
    monkeypatch.setattr(s10_premium, "_load_navs_lgdb", lambda: _nav("2026-11-04", 2.30))

    out = s10_premium._load_navs()

    assert out["159915"]["nav"] == 2.30


def test_axdata_nav_query_filters_by_pool_codes(pref_dir, monkeypatch):
    """`fund_nav` 是历史全表，必须按池代码过滤。

    不带过滤的全表查询在历史累积到 10 万行后会因单页上限直接报错，表现为
    「AxData 不可用」而实际只是查询方式不对。
    """
    captured: dict = {}

    def fake_load_latest(codes=None, **kwargs):
        captured["codes"] = list(codes or [])
        return _nav("2026-11-10", 2.51)

    from app.services import axdata_fund_nav

    monkeypatch.setattr(axdata_fund_nav, "load_latest", fake_load_latest)

    out = s10_premium._load_navs_axdata()

    assert out["159915"]["nav"] == 2.51
    assert captured["codes"], "必须传入池代码，不能拉全表"
    assert set(s10_premium.S10_POOL_DEFAULT).issubset(captured["codes"])
