"""跨层共享的**数据契约**（列清单、单位、参考价、涨跌停）。

为什么单独一个目录
==================
这些契约此前靠「复制传播」：分钟列清单有 3 套、`ref_close` 有 4 份、
除权参考价有 3 份、涨跌停幅度表有 4 份。副本之间没有任何机制保证一致，
于是「改了 A 忘了 B」变成一类反复出现的缺陷（见二开台账 §51）。

本目录的规矩只有两条：

1. **只依赖标准库 + polars/numpy**，不 import 任何 `app.*` 兄弟模块。
   插件（`app/plugins/*`）与运维脚本都要能直接 `from app.core_rules... import ...`，
   不会因为牵进 `indicators.pipeline` 这类重模块而形成环或拖慢启动。
2. **这里只有口径，没有 IO**：不读文件、不查库、不写日志。纯函数 + 常量。

本 `__init__` **刻意不 eager import 子模块**：`schema` 只需要 polars，而
`price_limits` / `ref_price` 需要 numpy。让调用方按需 `from app.core_rules.schema
import MINUTE_COLS`，避免「只想拿一个列清单却顺带初始化 numpy」。

模块划分
========
* :mod:`schema` —— 各表 canonical 列清单与 dtype（日K/分钟/enriched/财务）
* :mod:`units` —— 成交量/成交额的唯一换算点（`lot` → 手，`amount` 恒为元）
* :mod:`ref_price` —— 两种「昨收」：交易所除权参考价、除权事件参考价
* :mod:`price_limits` —— 涨跌停幅度、无涨跌幅窗口、涨跌停价取整

与上游文件的关系
================
上游已有的 `app/price_limits.py` / `data_providers/minute_normalizer.py` /
`services/kline_sync.py` **不在本阶段被改写**（§6 硬约束：不在上游文件上叠
顺手的小改）。这些文件里的同名口径由 `backend/tests/test_contract_core_rules.py`
逐值钉住：任何一侧漂移，测试立刻红，而不是等数据错位几周后才发现。

因此本阶段的达成状态是「**一个权威 + 若干被测试钉住的副本**」，不是「物理上
只有一份」—— 副本大多落在上游文件里，删掉它们要付升级冲突的代价，而钉住它们
只需要一个测试文件。
"""

from __future__ import annotations

__all__ = ["price_limits", "ref_price", "schema", "units"]
