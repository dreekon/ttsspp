# 归档文档（2026-11-11 整理）

这里放**已经结束的施工**：一次性交接、当次审核报告、专项待办清单、历史盘点。
它们的结论可能仍被引用，但**不再维护**，其中的「当前状态 / 待办 / 数字」都不代表今天。

判断一份文档该不该进这里，看一个问题：**它还有没有人要按它做事？**
没人按它做事、只是「留个证据」的，就该归档。

## 目录

| 文件 | 是什么 | 为什么归档 |
| --- | --- | --- |
| `audit-2026-11-09.md` | 2026-11-09 全项目审核（5172 项测试、数据源切换评估） | 审核已交付；结论已被 `secondary-development-changelog.md` §39/§42–§47 逐条落实 |
| `audit-2026-11-09-fix-review.md` | 上述审核的修复交付说明 | 同上，改动已进台账 |
| `handoff-2026-10-21.md` | 换机交接（定时任务治理） | 任务治理已完成，调度现由 TSP 自带 APScheduler 承担 |
| `handoff-2026-11-06-night.md` | 2026-11-06 夜交接 | 已被 v0.3.31 交接取代 |
| `handoff-2026-11-06-v0.3.31.md` | v0.3.31 升级后交接 | 已被 v0.3.33 / v0.3.34 取代 |
| `handoff-2026-11-07-v0.3.33.md` | v0.3.33 升级后交接 | 已被 v0.3.34 取代（见台账 §40） |
| `health-check-stale-assertions-2026-10-21.md` | 体检脚本过期断言诊断 | 只诊断未改，结论已并入 v2 |
| `health-check-v2-2026-11-05.md` | 体检脚本 v2 重写说明 | 脚本本身是活代码；说明文档不再需要跟着改 |
| `data-architecture-audit-2026-11-05.md` | 数据架构审核（6 个真实缺陷） | 缺陷已修，复现命令仍可查 |
| `data-remediation-plan-2026-11-05.md` | 上述审核的施工图（R1–R12） | 已施工完毕；`R3` / `§8.1` / `§8.2` 仍被代码注释引用，所以**保留不删** |
| `todo-inventory-2026-11-05.md` | 全项目待办总账（D*/M* 编号） | 编号仍被别的文档引用，但条目状态已过时 |
| `data-architecture-todo-2026-11-07.md` | 数据架构改造待办（D01–D20） | 全部完成；`D16` 仍被 `live_retention.py` 引用 |
| `data-contract-health-handoff-2026-11-06.md` | 数据契约 / 健康检查交接 | 交接已完成 |
| `todo-priority-2026-11-06.md` | 待办优先级重排（T1–T16） | 存量问题记录，不再是施工清单 |
| `task-matrix-2026-10-20.md` / `.html` | 四套调度器 × 50 件任务的归属矩阵 | 调度已收敛到 TSP 一家，矩阵失去对象 |
| `tsp-33jobs-audit-2026-10-20.md` / `.html` | 32 件 TSP 任务逐条审计 | 同上 |
| `cron-inventory-2026-10-20.md` | 定时任务全量台账 | 同上 |
| `workbuddy-automations-archive-2026-10-20.md` | WorkBuddy 自动化搬迁记录 | 搬迁已由 `jobs/trading_scripts.py` 承接 |
| `hermes-cron-archive-2026-10-20.json` | Hermes cron 原始导出 | 纯证据，代码里已无引用 |
| `macos-local-network-privacy-2026-10-21.md` | macOS 本地网络权限排查 | 一次性环境问题，已解决 |
| `upgrade-v0.3.31-impact-2026-11-06.md` | v0.3.31 升级影响评估 | 已升级完毕，影响面进了台账 |

## 不进这里的东西

- **还在被代码引用的文档**：`data-remediation-plan-2026-11-05.md` 的 `R3`/`§8.1`/`§8.2`、
  `data-architecture-todo-2026-11-07.md` 的 `D16` 都被源码注释按「章节号」引用。
  归档（而不是删除）就是为了让这些引用还能解析。
- **活文档**：`data-structure.md`、`data-dictionary.md`、`upgrade-manifest.yaml`、
  `known-gaps.yaml`、`secondary-development-changelog.md`、`agent-facts.yaml` 等留在 `docs/` 根。
- **设计文档**：`axdata-integration-design.md`、`eltdx-integration-plan.md` 这类「为什么这么设计」
  的记录不归档 —— 它们不随实现过期，是实现的原因，不是实现的状态。

## 归档时做了什么

1. 文件整体移入本目录，**内容不改**（历史证据不能改）。
2. 跨目录的 Markdown 链接改成 `../xxx.md`；指向同目录其他归档文件的链接保持不变。
3. `docs/` 根与 `AGENTS.md` 里指向被归档文件的链接同步改路径。
4. 链接完整性校验：本目录 0 处断链。
