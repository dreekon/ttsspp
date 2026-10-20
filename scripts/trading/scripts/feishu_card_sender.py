#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
feishu_card_sender.py — 飞书消息底座

用法：
    from feishu_card_sender import send_card

    # 发到配置的默认目标（群聊或个人）
    send_card("内容", title="标题")

    # 临时指定目标
    send_card("内容", chat_id="oc_xxx")         # 指定群聊
    send_card("内容", user_id="ou_xxx")         # 指定用户

自动管理 token 缓存，无需每次重新获取。
目标配置在 ~/.hermes/trading-db/feishu_config.json，自动读取。
"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()
import json, os, sys, time, urllib.request

_CACHE_FILE = os.path.expanduser("~/.hermes/trading-db/feishu_token_cache.json")
_CONFIG_FILE = os.path.expanduser("~/.hermes/trading-db/feishu_config.json")
_APP_ID = "cli_aabcf917e738dbd8"
_APP_SECRET = "kIYAd652lHSo0TpEQ9RyM8co7l4n12WC"
_DEFAULT_GROUP = "oc_0c38a68806cd127f00f2999ee151da44"


def _ensure_config():
    """确保配置文件存在，默认发到群聊"""
    if not os.path.exists(_CONFIG_FILE):
        os.makedirs(os.path.dirname(_CONFIG_FILE), exist_ok=True)
        with open(_CONFIG_FILE, "w") as f:
            json.dump({
                "default_target": "chat",
                "default_id": _DEFAULT_GROUP,
            }, f, indent=2)


def _get_config():
    """读取目标配置"""
    _ensure_config()
    try:
        with open(_CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return {"default_target": "chat", "default_id": _DEFAULT_GROUP}


def _get_token():
    """获取 tenant_access_token，带文件缓存"""
    now = time.time()
    if os.path.exists(_CACHE_FILE):
        try:
            with open(_CACHE_FILE) as f:
                cached = json.load(f)
            if cached.get("expires_at", 0) > now + 60:
                return cached["token"]
        except Exception:
            pass

    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": _APP_ID, "app_secret": _APP_SECRET}).encode(),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req) as r:
        data = json.loads(r.read())
        token = data["tenant_access_token"]
        expire = data.get("expire", 7200)

    os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
    with open(_CACHE_FILE, "w") as f:
        json.dump({"token": token, "expires_at": now + expire - 300}, f)
    return token


def send_card(md_text, title=None, template="blue", chat_id=None, user_id=None):
    """
    发送卡片到飞书

    Args:
        md_text:    Markdown 文本
        title:      卡片标题
        template:   颜色模板
        chat_id:    群聊 ID（优先于配置）
        user_id:    用户 ID（优先于配置和 chat_id）
    """
    sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
    from feishu_card import send_card_openapi

    # 确定目标
    if user_id:
        receive_id = user_id
        receive_id_type = "open_id"
    elif chat_id:
        receive_id = chat_id
        receive_id_type = "chat_id"
    else:
        cfg = _get_config()
        receive_id = cfg.get("default_id", _DEFAULT_GROUP)
        receive_id_type = "open_id" if cfg.get("default_target") == "user" else "chat_id"

    token = _get_token()
    ok, resp = send_card_openapi(
        token, receive_id, md_text, title=title, template=template,
        receive_id_type=receive_id_type,
    )

    # token 可能过期，重试一次
    if not ok:
        _clear_cache()
        token = _get_token()
        ok, resp = send_card_openapi(
            token, receive_id, md_text, title=title, template=template,
            receive_id_type=receive_id_type,
        )

    return ok, resp


def _clear_cache():
    if os.path.exists(_CACHE_FILE):
        os.remove(_CACHE_FILE)


if __name__ == "__main__":
    # 自测：发到默认目标
    ok, resp = send_card(
        "# 测试\n\n| 项目 | 状态 |\n|---|---|\n| 消息底座 | ✅ 就绪 |\n| 目标 | 群聊（默认） |",
        title="消息底座测试",
    )
    print(f"发送: {'✅' if ok else '❌'}")
