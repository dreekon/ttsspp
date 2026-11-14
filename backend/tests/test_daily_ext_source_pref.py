"""`daily_ext_source` 偏好契约：默认 axdata、只接受白名单、非法值不落盘。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.services import preferences


@pytest.fixture
def pref_dir(tmp_path: Path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.setattr(preferences, "_cache_sig", None)
    return tmp_path


def test_default_is_axdata(pref_dir):
    assert preferences.get_daily_ext_source() == "axdata"


def test_rejects_lgdb_after_removal(pref_dir):
    """LGDB 回补分支已下线: 旧配置值不再合法, getter 自愈回默认 axdata。"""
    preferences.save({"daily_ext_source": "lgdb"})
    assert preferences.get_daily_ext_source() == "axdata"


def test_rejects_unknown_value_without_persisting(pref_dir):
    preferences.save({"daily_ext_source": "bogus"})
    assert preferences.get_daily_ext_source() == "axdata"
    assert preferences.load().get("daily_ext_source") == "bogus"
