#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 读服务端点单一真源。

2026-11-01 读服务从 10.10.10.15:7899 迁至 10.10.10.10:7899 (NAS)，
.15 降为备份并已停服。此处集中收口，避免散落硬编码 —— 散落正是
迁移时漏改 11 处、全部打到 502 却无人发现的原因。

迁移时实测:
    http://10.10.10.10:7899/?cmd=len&t=日k&json=1 -> 19981771   (NAS, 在用)
    http://10.10.10.15:7899/?cmd=len&t=日k&json=1 -> HTTP 502    (备份机, 已停服)

请注意 `scripts/` 下的独立脚本不使用本模块：它们不 import app 包，
以 `python xxx.py` 直接运行，端点各自维护（另案处理）。
"""
from __future__ import annotations

import os

DEFAULT_LGDB_URL = "http://10.10.10.10:7899"


def get_lgdb_url() -> str:
    """当前 LGDB 端点。环境变量 LGDB_URL 优先 (备份机切换不改代码)。"""
    return (os.environ.get("LGDB_URL") or DEFAULT_LGDB_URL).rstrip("/")


# 模块级常量在 import 时求值一次 —— 这是刻意的：现有调用点都是模块级常量
# 持有者，改成函数会波及全部调用点。运行中改 LGDB_URL 环境变量不生效，
# 需要重启进程（与既有行为一致）。
LGDB_URL = get_lgdb_url()
