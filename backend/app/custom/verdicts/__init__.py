"""判据账本（verdicts）扩展入口。

把 AI 复盘结论与策略信号落成「可证伪记录」：用户写下一句话判据 + 截止交易日，
到期后手动判 met / broken / dropped，累积成校准表。对齐 vibe-astock 的克制设计：
不算涨跌、不算胜率、不替用户下结论。

纯 L2 外挂：新增 JSONL 存储 + 独立路由 + 前端页面，不改任何核心链路。
"""

from __future__ import annotations

from app.extensions import BACKEND_EXTENSION_API_VERSION, BackendExtensionRegistrar

EXTENSION_ID = "official.verdicts"
EXTENSION_API_VERSION = BACKEND_EXTENSION_API_VERSION


def setup(registrar: BackendExtensionRegistrar) -> None:
    from .routes import build_router

    registrar.include_router(build_router())


def startup(context) -> None:
    """核心启动完成后注入数据目录，初始化判据存储。失败只记日志，不阻止启动。"""
    import logging

    from .routes import init_store

    logger = logging.getLogger(__name__)
    try:
        init_store(context.data_dir)
    except Exception:
        logger.exception("verdicts store init failed")
