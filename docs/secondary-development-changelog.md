# 二开变更台账（Secondary Development Changelog）

本仓库在上游官方版本之上叠加了二开改动。本文登记这些改动的落点、开关与默认态，供**升级前复核**使用。
约定与分级见 [`secondary-development.md`](secondary-development.md)；数据契约与验证要求见 [`CONTRIBUTING.md`](../CONTRIBUTING.md)。

## 0. 基线

| 项 | 值 |
| --- | --- |
| 当前 `VERSION` | `v0.3.34` |
| 二开基线（上游） | `78def8bc`（tag `v0.3.34`） |
| 上游远端 | `upstream` = `https://github.com/shy3130/tick-stock-panel.git` |
| 二开分支 | `main`（`port/nas-a-tier` 是迁移前的旧名，见 §9.1） |
| 升级冲突面清单 | [`upgrade-manifest.yaml`](upgrade-manifest.yaml)（`scripts/ops/upgrade_surface.py` 校验） |
| **硬约束 1** | `data/` 必须保持纯 `date=YYYY-MM-DD/` 分区；**不得引入 `partition_layout.py`（`year=` 分区）** |
| **硬约束 2** | **不动上游功能与结构**：官方文件只在「非改不可」时改，且必须登记进 `upgrade-manifest.yaml` 的 `core_patches`；能在本地独占模块里等价实现的，一律不改官方文件（理由见 §48.3） |

升级前先提交工作区（未提交内容不进入预演），再执行只读预检：

```bash
python3 scripts/upgrade_check.py <目标Tag或分支>   # 冲突预演（git merge-tree）
python3 scripts/ops/upgrade_surface.py             # 升级面审计：官方文件改动是否都已登记
```

## 1. 已落地的外挂能力（A 档）

| # | 能力 | 接入方式 | 落点文件 | 默认态 | 激活条件 | 失败行为 |
| --- | --- | --- | --- | --- | --- | --- |
| A1 | 任务报告看板 | **L2 扩展注册** | 后端 `backend/app/custom/wb_tasks.py`；前端 `frontend/src/custom/wbtasks/`；存储 `backend/app/services/wb_task_store.py` | 常开 | 无 | 扩展加载失败（loader 记 warning）→ 端点与页面**一并消失** |
| A2 | 当日分时内存缓冲 | L3 源码接线 | `services/intraday_buffer.py`；`services/quote_service.py`；`api/kline.py` | **关**（缓冲恒空） | `realtime_quotes_enabled=true` 且处于连续竞价时段 | 读取异常→回退空表；**不落盘**，跨日/重启自清 |
| A3 | 异动行业/概念列 | L3 源码接线 | `api/abnormal.py`；`services/abnormal_moves.py`；前端 `pages/AbnormalMoves.tsx`、`lib/api.ts` | 常开 | `ext_hy_ths` / `ext_gn_ths` 扩展数据存在 | 缺数据或加载异常→字段为 `null`，异动本体照常展示 |
| A4 | 分时接口性能 | L3 源码 | `tickflow/repository.py`；`api/kline.py` | 常开（透明优化） | 无 | 遇**非 `date=` 目录**（布局被改坏）→ 回退全量 glob，静默不漏数据 |
| A5 | 因子页时区白屏 | L3 前端 | `pages/backtest/MiningWorkbench.tsx`；`lib/date.ts` | 常开（修复） | 无 | — |
| A6 | 数据状态接口提效 | L3 源码 | `api/data.py`；`jobs/daily_pipeline.py` | 常开（透明优化） | 无 | `year=` 分支**仅只读兼容**，本机恒 `date=` 不触发 |
| A7 | ETF 分钟K 同步 | L3 源码 | `services/preferences.py`；`services/kline_sync.py`；`jobs/daily_pipeline.py` | **关** | `get_etf_minute_sync_enabled()` 为真 **且** 数据源具分钟能力 | 无能力→静默跳过；数据写**独立目录** `data/kline_etf_minute/`，不污染股票分钟表 |
| A8 | ETF 回补策略修正 | L3 源码 | `jobs/daily_pipeline.py` | 随 A7 | 同 A7 | — |
| A9 | enriched 补 name/股本 | L3 源码 | `tickflow/repository.py` | 常开 | 无 | instruments 缓存缺失→先刷新；ETF name 回退 JOIN 失败→记 `warning`（不再静默） |
| A10 | S10 溢价监控卡 + 盘中推送 | L3 前端 + 调度 | 前端 `components/dashboard/S10PremiumWidget.tsx`、`components/dashboard/registry.tsx`；后端 `api/s10_premium.py`、`services/s10_events.py`、`services/s10_push.py`、`jobs/trading_scripts.py` | 常开 | 处于连续竞价时段（推送） | 净值取不到→LOF 兜底（先取 `cfg`，历史 `cfg` 未绑定 P0 已修）；token 缺失→静默不推 |
| A11 | 交易脚本族并入仓库 | L3 源码 + 脚本 | 后端 `jobs/trading_scripts.py`、`services/news_analysis.py`；脚本 `scripts/trading/`（含 `hermes_scripts/`；`.venv`/`news/`/`logs/` 不入库） | 常开 | 无 | 执行器注入 `HOME`/`TRADING_BASE`，缺脚本或失败只记 `WARNING` |
| A12 | 回补写入口径：不删品种、不裁列 | L3 源码 | `services/lgdb_backfill_lof_etf.py::write_into` / `_merge_partition_frame`；运维脚本 `scripts/ops/repair_etf_daily_missing.py` | 常开 | 无 | 合并失败按天跳过并打印，不静默丢行 |

### A12 说明（2026-11-05）

`write_into` 原来用「ext∩维表」当白名单，并**顺手把既有分区里的域外品种删掉**，
还把分区 `select` 裁成 8 列。2026-11-04 因此丢了 87 只 REIT/LOF（它们不在
`kline_etf_daily_ext` 里），同日 `source` 列也被裁掉。

现在三条边界由测试锁死（`backend/tests/test_lgdb_backfill_write_into.py`，8 条）：

1. `allowed` 只过滤本次新写入，**不再删除既有行**；清污染必须显式 `purge=True`
2. 合并保留既有全部列（`source` / `quote_ts` / `turnover` …），新行按 `fill_columns` 打标
3. 新建分区前与「更早的最近一个分区」比品种，缺品 > 3 只**拒绝创建**

值优先级：默认既有值优先（防 LGDB 的 `amount=0/10000` 盖掉真值）；
`auth_columns` 里的列由权威源覆盖，实现「盘后用权威数据覆盖价格」。

### 1.1 开关矩阵（谁能静默启用/关闭外挂）

| 能力 | 开启方式 | 关闭方式 | 备注 |
| --- | --- | --- | --- |
| A1 任务报告 | 无开关，常驻 | 删除 `backend/app/custom/wb_tasks.py` 与 `frontend/src/custom/wbtasks/` | 删除即卸载；`POST` 需 `push:wb` scope 令牌 |
| A2 当日分时缓冲 | 随核心 `realtime_quotes_enabled` **隐式**生效 | 关闭实时行情即停喂 | 无独立开关；"尽力增强、失败降级"是合规范式 |
| A3 异动归属列 | 随扩展数据存在**隐式**生效 | 移除 `ext_hy_ths`/`ext_gn_ths` 配置 | 同上，无独立开关 |
| A4 / A6 | 常驻（透明优化） | 无需关闭 | 有等价性与调用点守卫测试保护 |
| A7 / A8 ETF 分钟 | `preferences.get_etf_minute_sync_enabled()` | 关闭该偏好 | 唯一走 preferences 的显式开关 |

> 设计取舍：A2/A3 不给显式 feature flag —— 二者是"缺数据/异常即降级"的增强，加开关只会扩大配置面与误配风险（详见 `docs/` 评审台账 "不建议做" 一节）。

## 2. 上游高冲突热点登记

本二开改动触及或曾触及以下热点（`secondary-development.md` §5.2）。升级时**重点复核**：

| 文件 | 本次改动 | 复核点 |
| --- | --- | --- |
| `backend/app/main.py` | 曾新增 `wb_tasks` 路由，**已迁出**（走 `app/custom/` 扩展） | 当前无残留改动；确认上游对 `include_router` 列表的变更 |
| `backend/app/api/data.py` | A6：`_STORAGE_TTL=900`、`_INSTRUMENTS_TTL`、`invalidate_storage_only()`、`_real_date_range`、`_trading_days_from_partitions` | 缓存失效链路与 `year=` 只读兼容分支 |
| `backend/app/tickflow/repository.py` | A4 `_daily_partition_files` + 三个 `_scan_*_symbol`/`_scan_daily_batch`；A9 instruments 顺序保险 + 兜底 JOIN | 分区枚举的 `None` 回退语义、enriched 冷启动顺序 |
| `backend/app/jobs/daily_pipeline.py` | A7/A8：ETF 分钟段、`history_start`、`_invalidate` 连带清 storage | stage 失效点与 `_invalidate(None)` 兜底 |
| `backend/app/services/kline_sync.py` | A7：`_minute_table(asset_type)` 贯通迁移/清理 | asset_type→表名的唯一落点 |
| `frontend/src/lib/api.ts` | A1：新增 `WbTask`/`WbTasksResp` 类型与 `api.wbTasks()` | 与后端响应结构一致性 |
| `frontend/src/lib/queryKeys.ts` | A1：新增 `wbTasks` 键 | 键冲突与 SSE 失效前缀 |

**已从热点退出**（改走扩展契约，降低 merge 冲突）：`frontend/src/router.tsx`、`frontend/src/components/Layout.tsx`、`backend/app/main.py` 三处不再包含 A1 的接线。

## 3. 相对内网 NAS 生产实例的差异（本机修正）

| 项 | NAS 实现 | 本机修正 | 原因 |
| --- | --- | --- | --- |
| A7 落盘路由 | `_persist` 闭包**写死** `kline_minute` | 按 `asset_type` 路由到 `kline_etf_minute` / `kline_minute` | NAS 上 `kline_etf_minute` 恒为 0 分区（ETF 分钟写进了股票表） |
| A7 清理 SQL | `_cleanup_null_datetime_minute` 的 SQL 写死 `FROM kline_minute` | SQL 随 `asset_type` 选视图 | 否则 ETF 清理会依据**股票视图**状态删 **ETF 文件** |
| A7 迁移 | `_migrate_symbol_to_date_partition` 硬编码 `kline_minute` | 加 `asset_type` 参数 | ETF 同步曾顺带触发股票分钟迁移 |
| A9 ETF name 回退 | 无（未触发该分支） | 修 `repository.py` 的 `or pl.DataFrame()` 真值缺陷 | polars DataFrame 在布尔上下文必抛 `TypeError`，导致回退 JOIN 从未生效、ETF `name` 恒 `null` |
| 布局 | 引入 `partition_layout.py`（`year=`） | **不引入**，保持 `date=` | 本机硬约束 |
| A2 缓冲 | —— | 保持纯内存、跨日清空 | 见 §1.1 |
| A10 事件账本 | 事件文件路径写死在 `api/s10_premium.py`，`services/s10_push.py` 反向 import API 层 | 路径/读原语上移 `services/s10_events.py`；warn 态**只回放当日事件**并跨日清零 | 服务层不得 import API 层（`test_layering_no_service_to_api`）；回放全部历史会让昨日 `enter_warn` 永久抑制今日提醒 |
| A11 脚本位置 | 脚本族在仓外 `/vol1/1000/appdata/trading`，靠 `$HOME` 拼路径 | 整体并入 `<repo>/scripts/trading/`，路径全部改绝对 | `tsp.service` 无 `HOME`，而脚本普遍 `set -u` 且引用 `$HOME`，导致 `briefing_materials.sh` rc=1 |

## 4. 提交记录

| commit | 内容 |
| --- | --- |
| `bbeb769` | `feat(addon)`: 移植 NAS A 档 9 项外挂功能（A1–A9） |
| `6bf985a` | `test(addon)`: 补 A1–A9 质量闸门（49 例，含调用点 spy 守卫） |
| `337573e` | `fix(addon)`: 外挂功能收尾（A4 / A1 / A6 / A7 / A9，含 1 处 P0） |
| 结构收敛（本批） | `refactor(addon)`: A1 改走扩展契约、日期工具归一、二开台账 |

## 5. 待办 / 未启用项

- **A2 未启用**：`realtime_quotes_enabled=false`，缓冲恒空。启用前须走准入清单（数据前提、241 根桶口径、内存峰值、`/api/intraday/status` 自检）。
- **A3 需先拉扩展数据**：`ext_hy_ths` / `ext_gn_ths` 快照未拉取时两列显示 `—`。
- **A7 默认关**，且本机分钟源（TickFlow Free 档）无分钟权限；建议切 `lgdb` 分钟源后再启用。
- **数据布局守卫的 CI 局限**：`test_no_year_partition_in_repo_data` 在 `data/` 缺失时会 `skip`；无 `data/` 的环境里由同文件不依赖真实 `data/` 的用例兜底，但应知悉。
- **未做**：A6 配置项外置到 preferences、`_load_ext_value_maps` 上移服务层、把通用修复（A4/A6/A9）提上游 PR（需确定远端目标与 PR 流程）。

---

## 6. 2026-10-15 → 10-17 新增外挂（B 档：S10 / 数据链路 / 自动化搬迁）

> 本节由 2026-10-17 补录。§0–§5 于 2026-10-11 写成，此后新增能力未登记。
> **教训：** 本台账在 v0.3.6/v0.3.7「同步官方代码树」中曾整文件丢失，10-17 从
> git 历史 `07509a2` 恢复。今后每次升级后须核对 `docs/` 下二开文档是否仍在。

| # | 能力 | 接入方式 | 落点文件 | 依赖上游 | 失败行为 |
| --- | --- | --- | --- | --- | --- |
| B1 | S10 溢价监控 API | L2 新路由 | `api/s10_premium.py`（GET `/api/s10/premium`、`/history`、`/config`） | 否（新文件） | LGDB 净值不可用时 `nav=null`，现价仍出 |
| B2 | S10 溢价监控页 | L3 前端 | `pages/S10Premium.tsx`、`router.tsx`、`Layout.tsx` | 否 | 页面 404，API 仍可用 |
| B3 | S10 dashboard 卡片 | L3 前端 | `components/dashboard/S10PremiumWidget.tsx`、`registry.tsx`、`layout.ts` | 否 | 卡片不渲染 |
| B4 | S10 盘中 30min 推送 | scheduler | `services/s10_push.py`、`daily_pipeline.py` | 否 | job 报错记日志，不影响其他 job |
| B5 | 资金流接入 | L2+桥 | `api/moneyflow.py`、`components/MoneyflowPanel.tsx`、`StockPreviewDialogContent.tsx` | 桥 `/moneyflow` | 区块不显示 |
| B6 | gtimg 官方分钟K 拉取 | L3 服务 | `services/gtimg_minute.py` | 否（外网 gtimg） | 静默回退 LGDB/buffer |
| B7 | 分时每 5min 落盘 | scheduler | `services/intraday_persist.py`、`intraday_buffer.py`(+`dump_all`) | 否 | job 报错，buffer 仍内存可用 |
| B8 | LGDB 分钟历史回补 | 一次性工具 | `services/backfill_minute_from_lgdb.py`、`kline_sync.py` | LGDB `.15:7899` | 手动执行，失败不影响服务 |
| B9 | 交易脚本族搬迁(19 job) | scheduler | `jobs/trading_scripts.py`、`daily_pipeline.py` | 采集脚本在 NAS | 单 job 失败记日志 |
| B10 | 新闻分析 pipeline | scheduler+LLM | `services/news_analysis.py`、`trading_scripts.py` | AI provider | 无 key 时跳过 |
| B11 | 任务报告看板改版 | L2 扩展 | `frontend/src/custom/wbtasks/extension.tsx` | 否 | 扩展加载失败→页面消失 |

### 6.1 已知技术债（本次升级复核确认，非 v0.3.8 引入）

- ~~**`services/s10_push.py:68` 反向 import `app.api.s10_premium`** —
  违反「服务层不得 import API 层」棘轮守卫，`test_no_new_service_to_api_imports`
  自 `10dc1bb0` 起持续失败。已用 `pre-v0.3.8-upgrade-20261017` worktree 复现，
  **非本次升级引入**。修法：把 `_events_path` / `_load_warn_state` 上移到
  `services/`（参照 `ext_read.py` 先例），然后从 allowlist 移除。~~
  → **已解决（2026-10-20，v0.3.9 收敛）**：`s10_push` 现只依赖 `app.services.s10_events`，
  `test_no_new_service_to_api_imports` 的 `ALLOWLIST` 仅余上游自带的 4 条，
  backend 全量 2969 passed / 0 failed。
- **`DimensionMembersDialog.test.ts` / `neighborPrefetch.test.ts`** 用 `node:test`
  而非 vitest，被 vitest 收集时报 "No test suite found"。属既有问题。**仍未处理**（2026-10-20 复核仍在）。

## 7. v0.3.8 升级记录（2026-10-17）

| 项 | 值 |
| --- | --- |
| 升级前 HEAD | `99156691`（回滚 tag `pre-v0.3.8-upgrade-20261017`） |
| 升级后 HEAD | `ecedd931`（tag `v0.3.8-nas-synced`） |
| 方式 | `git diff v0.3.7 v0.3.8` → `git apply --3way`；沿用 v0.3.7 成功路径 |
| 上游规模 | 22 commits / 105 files / +5175 −222 |
| 冲突文件 | **1 个**：`frontend/src/lib/api.ts`（双方同插入点各加类型，手工合并取并集） |
| 自动合并 | `backend/app/main.py` 三路合并干净（本地 s10/moneyflow 路由 与 上游 upgrade_guard 并存） |
| 回滚备份 | `/root/tsp-pre-v0.3.8-20261017/port-nas-a-tier.bundle` |

### 7.1 上游 v0.3.8 与本项目的关系

| 上游变更 | 对我们 |
| --- | --- |
| 二次开发升级保护 `upgrade_guard`（+978 行） | **零生效** — 源码运行无 manifest，实测 `/api/upgrade-guard/status` → `enabled:false, reason:manifest_missing`。我们走 git，继续用 `scripts/upgrade_check.py` |
| 策略种子（补回 25 个内置策略） | **已触发** — 有 `kline_daily`+`watchlist` 被判定为升级用户，启动时写入 `data/strategies/custom` 25 个策略 + `.seeded_v1` 标记 |
| `enriched` warmup 有界重建（GH #480） | **有益** — 修缓存长期留冷；与本地 A9 区域不重叠，无冲突 |
| 板块轮动分钟 pct 脏点剔除（GH #473） | **有益** — 我们在用板块轮动 + 分时链路 |
| 策略安全校验 fail-closed（GH #475） | **有益** — AI 生成策略路径 |
| `cn_today()` 替换 `date.today()`（7 处） | **有益** — NAS 跑 Shanghai tz，服务端默认日期可能漂 |
| 数据源五挡盘口路由 / 模拟盘两处修复 | 中性 — 我们用 fuyao+LGDB，未开自定义五挡；模拟盘未实盘使用 |
| 页面包 → 页面插件改名 | 无影响 — 未使用页面包，`apiVersion: 1` 契约不变 |

### 7.2 升级后验证结果

| 项 | 结果 |
| --- | --- |
| backend pytest | **2884 passed** / 7 skipped / 1 xfailed / 1 failed（既有债务，见 §6.1） |
| `import app.main` | OK |
| frontend `tsc --noEmit` | **0 error** |
| frontend `pnpm build` | 通过（20.2s） |
| frontend vitest | **155/155 passed** |
| A1–A9 在位 | 全部 ✅ |
| B1–B11 文件在位 | 全部 ✅ |
| `/api/wb/tasks`、`/api/s10/premium`、`/api/s10/history`、`/api/moneyflow/daily`、`/api/kline/minute-range`、`/api/intraday/status`、`/api/strategies`、`/api/settings/plugins` | 全部 **200** |
| scheduler | 19 个 trading job + `_news_briefing` + `_s10_premium_push` + `_persist_buffer_tick/final` 全部注册 |
| 启动日志 | 无 ERROR / Traceback |

## 8. 待办

- [x] ~~修 §6.1 的 `s10_push.py` 层次倒挂（唯一红灯）~~ → v0.3.9 收敛后 backend 测试 2969 passed / 0 failed，已消失
- [ ] 决定 25 个种子策略的去留：保留→直接可用；不保留→删 `data/strategies/custom/*.py` 但**保留** `.seeded_v1`（否则重启复活）
- [ ] `test_no_year_partition_in_repo_data` 等既有 skip 项按需补
- [ ] 上游 GH #473/#475/#480 已自行修复 → A4/A9 类通用改进仍可提上游 PR（需定远端流程）

---

## 9. v0.3.9 升级记录（2026-10-20）

| 项 | 值 |
| --- | --- |
| 升级前 | 外挂基线 `5bca776`（tag `pre-v0.3.9-fork`） |
| 升级后 | `043f3ac`（merge 上游 `v0.3.9` / `a85edf2`） |
| 升级基点 | 上游 `v0.3.8` = `8f9251c` |
| 方式 | git 三方合并（`git merge v0.3.9`），非 `git apply --3way` |
| 上游规模 | 16 commits / 77 files / +4805 −930，**零文件删除** |
| 冲突文件 | **2 个**：`api/screener.py`、`api/watchlist.py`（其余 7 个交集文件自动合并） |
| 回滚点 | tag `pre-v0.3.9-fork`（外挂基线）、`pre-v0.3.9-upgrade-20261020`（快照） |

### 9.1 先决问题（已解决）：迁移后的目录原本没有 git

从 NAS 迁移到本机时打包排除了 `.git`，导致台账此前登记的 `port/nas-a-tier` 分支、
`pre-v0.3.8-upgrade-20261017` / `v0.3.8-nas-synced` tag **在本机全部不存在**，
`scripts/upgrade_check.py`（依赖 `git merge-tree`）也跑不了。

本次已重建：`git init` → 以上游 `v0.3.8` 为基 → 外挂改动单独提交 → `upstream` 远端指向
`https://github.com/shy3130/tick-stock-panel.git`。**今后代码目录（现为
`/Users/admin/projects/tsp`）是带 git 的路径。**

### 9.2 关键决策：core 读取层按「官方架构」收敛（方案 A）

冲突的真因不是功能打架，而是**同一批 ext 读取原语放哪**：

- 二开（v0.3.8 时期）把 `_load_ext_value_maps` / `_parse_ext_columns` / `_read_ext_dataframe` 等
  12 个符号上移到 `services/ext_read.py`，用于消灭 `quote_service` 的反向 import；
- 上游 v0.3.9 **没有采纳该方向**，把 `_load_ext_value_maps` / `_parse_ext_columns` 连同新的
  「日内多盘选盘 `@HH:MM`」语义继续留在 API 层，且 v0.3.9 自身仍有 4 处 service→api 反向 import
  （`data_integrity`→`api.data`、`extend_history`→`api.data`、`quote_service`→`api.overview` /
  `api.screener`）。

**决策：跟随官方架构，撤回 `ext_read.py`**，白拿官方的日内多盘能力，换取后续升级零适配。

| 改动 | 内容 |
| --- | --- |
| 删除 | `backend/app/services/ext_read.py` |
| 采用官方版 | `api/ext_data.py`（7 个原语回归）、`api/screener.py`、`api/watchlist.py` |
| import 改回官方写法 | `quote_service`、`api/alerts`、`api/abnormal`、`api/kline`、`custom/assistant/tools` |
| 测试放宽 | `test_layering_no_service_to_api.py` 重写为「只禁止**新增**倒挂」棘轮，白名单含官方自带 4 处；删去 4 组以 `ext_read` 存在为前提的定点断言 |
| 测试修正 | `test_kline_hot_path_memory.py` monkeypatch 目标改指向 `api.screener` |

> **代价（已知并接受）**：`quote_service` 等服务文件会反向 import `app.api.screener`，
> 分层不再干净；但这是**官方自身的设计**，棘轮只防我们在此基础上再加乱。

### 9.3 验证结果

| 项 | 结果 |
| --- | --- |
| backend pytest | **2969 passed** / 8 skipped / 1 xfailed / **0 failed** |
| 对比升级前基线 | 2884 passed / **1 failed** → 历史遗留的 `s10_push` 层次倒挂红灯**一并消失** |
| `import app.main` | OK |
| frontend `tsc --noEmit` | **0 error** |
| frontend `pnpm build` | 通过（19.69s） |
| frontend vitest | 176 passed（2 个已知 `node:test` 写法 FAIL，见 §6.1） |
| 外挂端点冒烟 | `/api/wb/tasks`、`/api/s10/premium`、`/api/s10/history`、`/api/moneyflow/daily`、`/api/intraday/status`、`/api/kline/minute-range`、`/api/strategies`、`/api/settings/plugins` 全部 **200** |
| 官方新功能 | `/api/ext-data/{id}/series` 已注册；`collapse_ext_rows_at` 在 screener/watchlist 生效 |
| 服务 | launchd `com.tickflow.tsp` 重启正常，`VERSION`/`pyproject`/`package.json` 三处均 v0.3.9 |

### 9.4 数据源无关性说明

本次升级**不涉及** `data/` 布局（仍是纯 `date=YYYY-MM-DD/`，未引入 `partition_layout.py`），
也不改变数据源路由（日K/实时/除权/财务 ← fuyao，分钟 ← LGDB）。迁移到 `.3` 后的运行环境不变。

## 10. WorkBuddy 定时任务下线与迁移（2026-10-20）

### 10.1 决策依据

| 事实 | 证据 |
| --- | --- |
| `wechatmp` 通道是空壳 | `settings.json` 仅有 `{"enabled":true,"connectionMode":"webhook"}`，无 webhookUrl/appId/appSecret → accountId 兜底 `wechatmp-passive`（显示名 WeChat MP Bot） |
| 推送 `succeeded` ≠ 送达 | 走云端 `POST https://www.workbuddy.cn/v2/backgroundagent/wechatmpProxy/push`，本地判定仅「HTTP 200 且 success!==false」，返回 notificationId 即记成功，无送达回执查询 |
| 消息落在小程序 | 绑定二维码为**小程序码**，消息进小程序会话页，不进微信聊天列表 → 用户「收不到」属实 |
| 微信机器人通道不可用于自动化 | `weixinClawBot`（`@im.bot`，6 次 `delivered`）历史可达，但 app.asar 内自动化推送只有 `pushAutomationResultToWechatmp` 与 `pushAutomationResultViaAiBot/ViaAssistantBot`（后者走 wecomaibot），**无 weixinClawBot 实现** |
| 不能承担时点任务 | 依赖桌面 App 在线 + 登录态，自动化日志 `jitterMs` 实测 23500~28612（20~30s 抖动） |

**结论**：WorkBuddy 定时任务全部下线，业务迁入 TSP APScheduler。

### 10.2 迁移对照

| 原任务 | 原调度 | 去向 |
| --- | --- | --- |
| A股周末交易复盘 | `FREQ=WEEKLY;BYDAY=SA;BYHOUR=10` | **TSP** `app/services/week_review.py` → job `tb_week_review`（周六 10:00） |
| TradingAgents每日更新检查 | `FREQ=DAILY;BYHOUR=2` | **TSP** `app/services/tradingagents_check.py` → job `tb_ta_check`（每日 02:00） |
| TSP 任务报告每日推送（21:30） | `FREQ=DAILY;BYHOUR=21;BYMINUTE=30` | **不迁移**：内容源 `tick-stock-panel` 与 WorkBuddy memory 均已不存在，任务自 10-11 起从未运行 |
| 其余 27 条 PAUSED 镜像 | — | **不迁移**：2026-09-15 批量镜像 Hermes，职责已由 TSP 承接 |

### 10.3 新增代码

| 文件 | 说明 |
| --- | --- |
| `backend/app/services/week_review.py` | 读 `scripts/trading/news/{YYYY-MM-DD}.md` 及 `_evening/_board_review/_midday/_briefing/_morning` 变体 → `ai_provider` 生成行为复盘 → 落 `{周五}_week_review.md` + 推 `wb_tasks`。按天限长 6000 字符（避免整体截断丢掉后几天），单日多版本按信息量优先排序。支持 `python -m app.services.week_review YYYY-MM-DD` 手工回补 |
| `backend/app/services/tradingagents_check.py` | 对 `/Users/admin/projects/trading-agents` 做 `git fetch` + `rev-list HEAD..origin/<branch>`，有上游提交才推 `wb_tasks`（含新提交列表与 `git pull --ff-only` 指引），无更新只写日志 |
| `backend/app/jobs/trading_scripts.py` | 注册 `tb_week_review`(sat 10:00) 与 `tb_ta_check`(mon-sun 02:00)，job 数 21 → **23** |

两处替代了原外部脚本依赖：`/Users/admin/projects/trading/scripts/check_update.sh` 与 `~/projects/trading/news/` 均已于 2026-10 删除，新实现不再引用任何仓外脚本。

### 10.4 验证结果

| 项 | 结果 |
| --- | --- |
| `week_review` 试跑（回补 10-12~10-16） | `ok`，1382 字，**素材 5/5 天**，落 `news/2026-10-16_week_review.md` |
| 报告质量 | 含一周轨迹表、量能/两融/连板晋级率等指标，缺失项如实标注「素材不足」，未编造 |
| `tradingagents_check` 试跑 | `{'ok': True, 'updated': False, 'behind': 0}` |
| scheduler 注册 | 日志 `trading scripts jobs registered: 23`，`Scheduler started` |
| 下次触发 | `tb_week_review` → 2026-10-24 10:00 Sat；`tb_ta_check` → 2026-10-21 02:00 Wed |
| 服务健康 | `http://127.0.0.1:8888/` → HTTP 200 |
| WorkBuddy 侧 | ACTIVE 3 → **0**；30 条全部 `PAUSED` 且 `next_run_at` 清空；最近 run 停在 22:18（人工触发那次） |

### 10.5 归档与回滚

| 项 | 位置 |
| --- | --- |
| 30 条自动化完整快照（含 prompt 全文） | `docs/archive/workbuddy-automations-archive-2026-10-20.md`（36 KB） |
| WorkBuddy 数据库备份 | `~/workbuddy.db.bak-20261020-2233-offline`（22 MB） |
| 调度注册文件备份 | `backend/app/jobs/trading_scripts.py.bak-20261020-2235` |

回滚方式：恢复数据库备份 + 把 `tb_week_review` / `tb_ta_check` 两条 job 从 `jobs` 列表移除并重启服务。

## 11. S10 溢价接入开放面 + MCP 桥（2026-10-23）

### 11.1 改动动机

S10 溢价套利是主线策略，但 `/api/s10/premium` 从未进入 `api_gateway._RULES`，
外部（MCP / 脚本 / 门户）用 Token 调用一律 403 —— 面板能看、程序拿不到。
本次把**只读快照**纳入开放面，并包成 MCP 工具给 DSH 用。

### 11.2 契约变更（Tier A 新增 1 个端点）

| 端点 | scope | 说明 |
| --- | --- | --- |
| `GET /api/s10/premium` | `read:market` | S10 池 ETF/LOF 溢价快照（现价聚合 + T-1 净值派生） |

**刻意不开放**（保持管理面最小）：

| 端点 | 理由 |
| --- | --- |
| `GET /api/s10/config` | 池配置回显（阈值/强弱档名单）属管理面 |
| `POST /api/s10/config` | 会写 `preferences.s10_config`，是写操作 |
| `GET /api/s10/history` | 溢价触发事件历史，本次未纳入（可后续单独评估） |

规则用**全路径** `("/api/s10/premium", "read:market")` 而非前缀 `/api/s10`：
前缀匹配语义为 `path == prefix or path.startswith(prefix + "/")`，若用前缀会连带
吞掉 `/config`，把写端点也放开。已在 `test_api_gateway.py` 加断言锁死该边界。

### 11.3 涉及文件

| 文件 | 改动 |
| --- | --- |
| `backend/app/services/api_gateway.py` | `_RULES` 新增 1 条（含注释说明为何用全路径） |
| `backend/tests/test_openapi_contract.py` | 快照 `EXPECTED_OPEN_ENDPOINTS` 增补该端点 |
| `backend/tests/test_api_gateway.py` | 新增 4 条断言：premium 放行、config(GET/POST)/history 拒绝 |
| `mcp-server/src/tsp_mcp_server/server.py` | 新增 `get_s10_premium` 工具（read:market 档） |

### 11.4 验证结果

| 项 | 结果 |
| --- | --- |
| 后端测试 | `test_openapi_contract` + `test_api_gateway` + `test_layering` → **18 passed** |
| Token 调 `/api/s10/premium` | **200**，10 只，`warn_count=1`（513100 纳指ETF 溢价 14.58%） |
| Token 调 `/api/s10/config` GET/POST、`/history` | **403**（边界成立） |
| 无 Token 调 `/api/s10/premium` | **401**（未登录，符合预期） |
| MCP 工具 | `get_s10_premium` 注册成功，返回 10 条 / 2.4KB；DSH 侧 `mcp__tsp__get_s10_premium` 可调 |

### 11.5 已知口径（非本次引入）

`change_pct` 在**盘前/当日无实时行情**时为 `null` 属**设计正确**：
`quote_date`（10-22）≠ 今天（10-23）时，代码刻意不把昨日涨跌当成今日涨跌。
盘中行情到位后自然有值，不要当 bug 修。

### 11.6 回滚方式

恢复 `backend/app/services/api_gateway.py.bak-20261023-092443` 及两个测试备份，
重启 `com.tickflow.tsp`，再从 `cordis.patch.yml` 移除 `mcp-tsp` 行即可。

## 12. S10 页面补动量参数（15 日斜率 / ATR / 候选池排名，2026-10-23）

### 12.1 问题

S10 页只展示溢价侧（现价 / T-1 净值 / 溢价% / 10% 阈值 / 强弱名单），而该策略
**本身是「合并动量 + 溢价提示」**——14:50 实盘信号脚本 `s10_live_signal.py` 的
核心是 15 日加权斜率排名，页面完全看不到斜率门槛、买入上限、ATR 止损倍数这些
决定买/持/切换的参数。

### 12.2 方案（L2，只读展示，不改判定逻辑）

| 项 | 落点 |
| --- | --- |
| 指标原语 + 参数单一来源 | 新增 `backend/app/services/s10_momentum.py`（`weighted_slope` / `adjust_for_ex_dividend` / `atr14` / `compute` / `strategy_params`） |
| 接口字段 | `GET /api/s10/premium` 每项新增 `slope/rank/in_pool/atr14/kline_date/slope_basis`；响应顶层新增 `momentum_pool` 与 `strategy_params` |
| 页面 | `frontend/src/pages/S10Premium.tsx` 加「斜率(15日)」「排名」两列（可排序）+ 动量候选池与参数只读面板 |
| 测试 | 新增 `backend/tests/test_s10_momentum.py`（8 条：斜率公式手算比对、除息拉升、ATR、排名连续性、现价拼接、盘后不覆盖、参数常量） |

关键取舍：

- **数据源用 LGDB `日k` 而非本地 `kline_etf_daily`**：后者对 LOF（`501225`/`160723`）
  近几日常缺分区（10-21 少 1 只、10-22 少 2 只），直接算会给出错误排名；LGDB 是全池
  齐全的一手历史库，且与实盘脚本 `lgdb_reader.fetch_klines` 同源。实测 10 只全量
  读取 + 计算 **0.57s**，配 600s 进程内缓存。
- **盘中现价拼接**：LGDB 当日盘后才入库，最新日K不是今天时用现价替换最后一根
  `close`（与脚本 `load_klines` 同规则），并在 `slope_basis` 标 `lgdb_daily+realtime`。
- **fail-closed**：取不到日K的标的 `slope/rank` 返回 `null`，页面显示 `—`，不伪造 0。
- **只读**：参数未进 `preferences.s10_config`，也没参与溢价告警判定。要可调必须
  先改实盘脚本并重跑回测（否则页面与实盘信号口径分叉）。

### 12.3 顺带修的两个显示问题

| 问题 | 修法 |
| --- | --- |
| 表格 `overflow-hidden`，加两列后窄屏（390px）右侧被裁掉且无法滚动 | 改 `overflow-x-auto` + `min-w-[720px]`；实测 390px 下 `scrollWidth=720 > clientWidth=364` 可横滑 |
| 排序用 `?? -999` 哨兵值，斜率/排名这类可正可负或全空的值排序失真；且「触发行置顶」会让非溢价列的排序看起来无效 | 空值恒排末尾；仅当排序键是 `premium_pct`（默认）时才把 warn 行置顶 |

### 12.3.1 表格末列「规则备注」下移到表下（2026-10-23 用户要求）

表格原本有 10 列，末列「规则备注」放的是每只标的的长文案（如
「溢价>10%后20日胜率30%/均值-2.9% (2026-08-07回测)」），把整表撑到接近视口宽度、
挤压数值列。改为：

- 删除末列，表格回到 9 列（代码/名称/现价/今涨跌/T-1净值/溢价%/斜率/排名/状态）；
- 表格正下方新增「备注」块，按当前排序逐行列出 `code + note`（强势豁免行显示
  「高溢价=强势, 不过滤」），无告警时显示「本池无告警或强势豁免标的」；
- 原独立「规则口径 (只读)」面板合并进同一块，用分隔线分上下两段 —— 用户要求
  「规则口径放这里」，即与备注同处表下，不再单独占一块。

`note` 字段仍在接口里原样返回，只是渲染位置变了，不影响任何调用方。

### 12.4 验证结果

| 项 | 结果 |
| --- | --- |
| 定向测试 | `test_s10_momentum` 8 passed；+ `test_api_gateway` / `test_openapi_contract` / `test_layering` 共 **26 passed** |
| 口径一致性 | 用 `scripts/trading/.venv` 直接跑 `s10_live_signal.py` 的 `load_klines`+`weighted_slope`+`calc_atr14`，10 只斜率/ATR **逐位相同**（如 159915 −1.4121 / 0.1046，160723 0.9340 / 0.0586） |
| 接口实调 | `mcp__tsp__get_s10_premium` 返回 10 项含斜率/ATR/`kline_date`，`momentum_pool=[{160723, 0.934, rank 1}]`，`strategy_params` 齐备 |
| 前端 | `npx tsc --noEmit` 无输出；`pnpm build` ✓ built；Chrome CDP 实测点「斜率」升序为 −1.9942→0.9340、点「排名」降序 #1 在最前；表头实测 9 列（备注列已移除），1440px 下 `scrollWidth=clientWidth=998` 不再有冗余宽度，390px 下 720/364 可横滑；两档截图均正常 |
| Ruff | 改动文件与 HEAD 基线同为 4 条历史告警（F401/SIM102/SIM300×2，非本次引入），未新增 |

### 12.5 回滚方式

删除 `backend/app/services/s10_momentum.py`、`backend/tests/test_s10_momentum.py`，
还原 `backend/app/api/s10_premium.py` 与 `frontend/src/pages/S10Premium.tsx`，
`pnpm build` 后 `launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp`。
接口新增字段是向后兼容的（前端已按可选字段处理），不回滚也不会破坏旧调用方。

## 13. 看板 S10 卡与 /s10 页对齐（2026-10-23）

### 13.1 问题

首页看板 `S10 溢价` 卡与同排的「概念热度 / 行业热度」明显不是一套视觉：

| 差异 | 原状 |
| --- | --- |
| 外壳 | 自写 `<section>` 无 `rounded-card/border/bg-surface` 组合（实际渲染出无边框的裸表） |
| 标题 | 手写标题行，不走 `SectionTitle`（缺左侧 accent 竖条 + 图标 + hint 的统一排版） |
| 数据 | 只有 代码/现价/今涨跌/溢价% 4 列，**没有**新版 `/s10` 的斜率与候选池排名 |
| 交互 | 行不可点（其它卡点行会开个股详情）；无高亮联动 |
| 取数 | 组件内裸 `fetch` + 自管 `setInterval`，没走 `api.ts` / TanStack Query |

### 13.2 改动

| 文件 | 改动 |
| --- | --- |
| `frontend/src/lib/api.ts` | 新增 S10 契约类型（`S10PremiumItem/S10StrategyParams/S10PremiumResp/S10Config/S10PremiumEvent/S10HistoryResp`）+ 4 个方法（`s10Premium/s10Config/s10SaveConfig/s10History`） |
| `frontend/src/lib/queryKeys.ts` | 新增 `QK.s10Premium`；**刻意不进 `SSE_INVALIDATE_PREFIXES`**（净值与日K不随行情 tick 变，进前缀会让 60s 轮询退化成秒级重拉） |
| `frontend/src/components/dashboard/S10PremiumWidget.tsx` | 重写：`rounded-card` 外壳 + `SectionTitle`（hint 放超阈数与净值日期，右上 ↗ 进完整页）+ 6 列（代码/名称/现价/今涨跌/溢价%/斜率）+ 底部「候选第1 / 池均」摘要；行可点开个股详情、跟随 `activeSymbol` 高亮；改用 `useQuery` |
| `frontend/src/components/dashboard/shared.tsx` | `SectionTitle` 增加可选 `action` 槽（右上自定义动作），与 `onConfig` 可并存；不影响既有调用方 |
| `frontend/src/components/dashboard/registry.tsx` | `s10-premium` 默认尺寸 6×8 → 4×9（与左右两张热度卡同宽同高），并接 `ctx.activeSymbol/openStock` |
| `frontend/src/pages/Dashboard.tsx` | `PreviewSource` 加 `'s10'`（卡片来源榜高亮与切股导航） |
| `frontend/src/pages/S10Premium.tsx` | 改用 `api.ts` 统一封装（含 config/history），删本地重复类型；**修 `useMemo` 启定时器的泄漏**（见 §13.3） |

### 13.3 顺带修的真缺陷

`S10Premium.tsx` 原先用 `useMemo(() => { const t = setInterval(...); return () => clearInterval(t) }, [])` 启轮询。
`useMemo` 的返回值是**被记忆的值**，不是 effect cleanup —— React 不会调用它。后果是离开 `/s10`
后 interval 永不清理，反复进出页面会把 30s 轮询叠加成 N 倍请求（后端每次都要打 LGDB）。
改为 `useEffect`（cleanup 才真正生效），并顺手把三处裸 `fetch` 收进 `api.ts`。

### 13.4 验证结果

| 项 | 结果 |
| --- | --- |
| 类型 | `npx tsc --noEmit` 无输出 |
| 构建 | `pnpm build` ✓ built |
| 前端测试 | `vitest run` → **33 files / 278 tests passed**；2 个失败为既有遗留（`neighborPrefetch`/`DimensionMembersDialog` 用 node:test 写，vitest 报 No test suite found，见 MEMORY 遗留待办①） |
| 后端测试 | `test_s10_momentum` + `test_api_gateway` + `test_openapi_contract` → 24 passed |
| 看板卡（1440/1600px，默认 4×9=298px 高） | 10 行**全部可见无滚动**（`scrollHeight=clientHeight=214`）；行高 19px（`py-0.5` + `leading-[13px]`，首版 `py-1` 会截掉最后一行，已压） |
| 看板卡（390px） | 卡片 378px 宽，名称列 `truncate` 省略，`document.scrollWidth == clientWidth` 无横向溢出 |
| 视觉对照 | 标题栏/边框/圆角/行 hover 与「概念热度」「行业热度」一致 |
| /s10 页 | 表格 9 列、排序、⚙️ 配置（阈值 10、勾选 10 只与后端一致）、📋 历史（11 条）均正常；2s 内 `premium` 请求 0 次（无叠加轮询） |

### 13.5 回滚方式

还原 `frontend/src/components/dashboard/S10PremiumWidget.tsx`、`registry.tsx`、`shared.tsx`、
`pages/Dashboard.tsx`、`pages/S10Premium.tsx`、`lib/api.ts`、`lib/queryKeys.ts`，`pnpm build` 即可。
`SectionTitle` 的 `action` 是新增可选属性，不回滚也不影响既有卡片。

## §14 ETF 维表同步保留 LOF/REIT（2026-10-24）

### 14.1 事故

`services/index_sync.py::sync_etf_instruments` 用上游
`exchanges.get_instruments(type=etf)` 的结果**整表覆写**
`data/instruments_etf/instruments_etf.parquet`。上游只返回纯 ETF（1769 只），
不含 2026-10-23 手工并入的 **383 只 LOF/REIT**（码段 160/161/162/163/164/165/
166/167/168/169/180/501/502/506/508）。2026-10-24 13:49 一次 `index_sync` 跑过之后：

```
13:48:42  ETF instruments 缓存已加载: 2142 只   ← 覆写前（含 LOF）
13:49:09  GET .../instruments?type=etf
13:49:10  ETF instruments 缓存已加载: 1769 只   ← 覆写后（LOF 全丢）
```

**后果链（数据没丢，是路由错了）**：

```
LOF 不在 etf 维表 → resolve_asset_type("501225.SH") 判 "stock"
  → 日K/分钟K 去查 kline_daily / kline_minute（LOF 不在其中）
  → 回退 LGDB，拿到 2~3 天前的陈旧数据
  → 而 kline_etf_daily / kline_etf_minute 里数据完好
```

实测症状：`/api/kline/daily?symbol=501225.SH` 返回 2026-10-20（应为 10-23），
`/api/kline/minute` 返回 2026-10-13（应为 10-23）；510300（纯 ETF）不受影响。

### 14.2 修法

在 `save_etf_instruments` **之前**补回基金码段，两处入口都接：

| 函数 | 改动 |
| --- | --- |
| `_preserve_fund_instruments(repo, upstream)` | 新增。从「现有维表 ∪ kline_etf_daily 近期 60 分区」找回基金码段标的，按 `symbol` 去重合并后再返回 |
| `sync_etf_instruments` | 落盘前调用 `_preserve_fund_instruments` |
| `sync_index_instruments` | ETF 分支落盘前同样调用 |

配套：

- `_FUND_SYMBOL_PREFIXES` 码段白名单（15 个前缀），实测与「日K有但上游无」的 383 只完全吻合
- `_FUND_SCAN_PARTITIONS = 60`：只扫最近 60 个分区（0.05s，覆盖全部 383 只）；全量 5265 分区要 3.2s 且结果相同
- `_fetch_fund_names`：名称从 LGDB `日k:<code>:<day>` 取，当日无 key 时退 `vals?num=-1` 取最新一条。**取不到的回退 symbol，不编造名称**
- 现有维表已有中文名的优先沿用，不重复打 LGDB

### 14.3 验证

| 项 | 结果 |
| --- | --- |
| 新增测试 | `tests/test_etf_instruments_preserve_fund.py` 6 例（分区找回 / 沿用现有名 / LGDB 补名 / 无基金码段 noop / 端到端落盘 / 上游返空） |
| 既有测试 | `test_index_sync_custom_daily.py` 7 例不受影响 |
| 全量后端 | **3093 passed, 8 skipped, 1 xfailed**（131s） |
| 真实数据恢复 | 维表 1769 → **2152 只**（383 只 LOF/REIT 全部回来，`asset_type` 全 `etf`，`name` 空值 0） |
| LGDB 取数 | 383 只名称 **1.1s** 全拿到（含 180/508 REIT、506 科创板基金） |
| 重启后 API | `501225.SH` → `name=全球芯片LOF` 最新 **2026-10-23**；`160723.SZ` → `嘉实原油LOF` 最新 **10-23**；分钟K `501225` 返 10-23 的 180 根 |

### 14.4 回滚

`git checkout backend/app/services/index_sync.py` 并删 `tests/test_etf_instruments_preserve_fund.py`。
维表本身可用 `data/.backup/instruments_etf-1769-before-lof-restore-20261024.parquet` 还原到事故态
（**不建议**——那会让 LOF 重新被判成 stock）。

### 14.5 遗留

- 上游每次 `index_sync` 仍会返回不含 LOF 的列表，靠本修复「补回」。若哪天要彻底解耦，
  应把 LOF 名单做成独立配置文件而非从 `kline_etf_daily` 反推。
- 82 只长期停牌/退市的 LOF（如 `180101`）当日无 key，靠 `vals?num=-1` 兜底拿名。
  若 LGDB 该标的整段被清，名称会退化成代码。

## §15 标的维表: 单个交易所失败不得整表覆写（2026-10-26）

### 15.1 事故

前端涨停列表里大批股票无名称显示「—」（`300584.SZ` / `301660.SZ` / `002535.SZ` /
`300296.SZ` 等），搜索端点同样查不到；沪市标的（`688071.SH` 华依科技）正常。

**根因**：`data/instruments/instruments.parquet` 从 **5889 行掉到 2821 行**，
深市 3068 只（000/001/002/003/300/301 段）**全部消失**，只剩沪市 2468 + 北交所 353。

**触发**：2026-10-26 09:10 的 `daily_pipeline` 内 `instrument_sync`：

```
09:10:10  instruments SH: 2468 stocks
09:10:19  get_instruments(SZ) failed: <html><body><h1>503 Service Unavailable</h1>
09:10:23  instruments BJ: 353 stocks
09:10:23  instruments synced: 2821 rows        ← 5889 → 2821
```

TickFlow 深市接口瞬时 503。`sync_instruments` 逐交易所拉取，任一所失败**只记
WARNING 便继续**，随后用「成功所的行」`atomic_write_parquet` 整表覆写。

### 15.2 为什么以前没暴露

同一段逻辑来自上游基线（`git show 4c9f6605:.../instrument_sync.py` 已含），
不是本次二开引入。10-23 15:35、10-24 13:38 两次同步 SH/SZ/BJ 全部 200，
都是 5889 行，所以从未触发。**上游服务偶尔 503 才是暴露条件。**

`_preserve_share_fields` 只按 `symbol` 左连接补「股本/涨跌停等列」，不做行级保留 ——
缺行无法自愈。且整所标的消失没有任何行数阈值告警。

### 15.3 修法

| 改动 | 说明 |
| --- | --- |
| `sync_instruments` 收集 `failed_exchanges` | 异常**或**返回空列表都算失败（空列表同样会冲掉整所） |
| 新增 `_merge_failed_exchanges(df, data_dir, failed)` | 从现有维表按 `_exchange_of(symbol)` 切出失败交易所的行，只补本轮缺的 symbol，列对齐后 `vertical_relaxed` 合并 |
| 新增 `_exchange_of(symbol)` | symbol 后缀 → `SH`/`SZ`/`BJ`，无法识别返回空串 |

**语义边界（重要）**：只补失败交易所。成功交易所仍以本轮结果为准，**已退市标的正常消失**，
不强行保留历史行 —— 否则维表会永久膨胀。

兜底：全部交易所失败 → 返回 0 且不落盘；无历史维表可补 → 仍写成功部分并告警。

### 15.4 验证

| 项 | 结果 |
| --- | --- |
| 新增测试 | `tests/test_instrument_sync_partial_failure.py` 6 例（单所失败补回 / 空返回补回 / 成功所退市正常消失 / 全所失败不落盘 / 无历史表写部分 / `_exchange_of`） |
| 既有 instrument 测试 | 45 passed |
| 全量后端 | **3099 passed, 8 skipped, 1 xfailed**（128.5s） |
| 真实恢复 | 重跑 `sync_instruments` → 维表回到 **5889 行**，深市 3068 只齐全；`300584.SZ` 海辰药业 / `301660.SZ` 粤芯半导 / `002535.SZ` 林州重机 / `300296.SZ` 利亚德 名称全部恢复 |
| 重启后 API | `/api/kline/instruments/search` 对上述代码均返回正确 symbol+name |

### 15.5 回滚

`git checkout backend/app/services/instrument_sync.py` 并删
`tests/test_instrument_sync_partial_failure.py`。事故态维表备份在
`data/.backup/instruments-2821-missing-SZ-20261026.parquet`（**不可用于恢复**，
它只含沪市+北交所）。

### 15.6 同类风险（未修）

`instruments_etf` 是同一模式（§14 已修 LOF 部分，但**没有**「单所失败」保护）。
`instruments_index` 同理。两者目前都靠 `save_*_instruments` 整表覆写，
若某个交易所接口 503，仍会丢整所标的。建议后续给 `save_*` 加统一的行数骤降守卫
（例如「新行数 < 旧行数 × 0.8 时拒绝落盘并告警」）。

## §16 realtime 混合 gtimg ETF + LOF 分钟K 回补（2026-10-26）

### 16.1 问题

| 现象 | 根因 |
| --- | --- |
| `etf_symbol_count` 恒为 0 | fuyao `snapshot_all()` **只返回股票**（5578 条全在 300/002/600/688/920 段），ETF/LOF 段 0 条 |
| ETF 当日日K 只能等盘后聚合 | 同上 —— 实时链路里根本没有 ETF 行 |
| LOF 分钟K 只有 2026-10-14 起 | `kline_etf_minute` 是 10-14 才接入盘中落盘；LGDB 里 LOF 从 **2026-06-24** 就有 |

### 16.2 realtime 混合方案

新增 `services/gtimg_realtime.py`（纯归一化，不做调度/不写盘）：

```
gtimg qt.gtimg.cn/q=  批量快照
  ↓ 500 只/批（URL 长度硬上限：1000 只 → HTTP 414）
  ↓ 实测 2152 只分 5 批 = 1.56s，返回 2085 条（67 只停牌/占位被丢）
  ↓ 归一成 realtime record（字段与 fuyao _map_snapshot_row 对齐）
quote_service._fetch_etf_realtime_gtimg()
  ↓ records = fuyao股票 + gtimg ETF/LOF
_process_full_market_records()  按维表自动分流 etf_records
```

**单位制（三处最易错 100 倍）**：

| 字段 | gtimg | 契约 | 处理 |
| --- | --- | --- | --- |
| `volume` | **手** | 手 | **原样透传**（不要 ÷100！） |
| `amount` | **万元** | 元 | **×10000** |
| `change_pct` | **百分数** | 小数制 | **÷100** |

**开关**：沿用 `realtime_pull_etf`（默认 False，与 TickFlow 路径同语义）。本次已置 True。

**丢弃规则**：现价 ≤0 或昨收 ≤0 的行直接丢（停牌/未上市占位，gtimg 对无效代码返回全 0 行；
这类行若进 realtime 会把 0 元成交价写进当日日K）。

**实测效果**：

```
2026-10-26 10:53:32  gtimg ETF 实时补齐: 2085/2152 只
2026-10-26 10:53:32  行情刷新: 5578 只股票, 2085 只ETF, 8 只指数, 耗时 2332ms
                                       ^^^^^^^^^^^ 原为 0
```

### 16.3 LOF 分钟K 回补

新增 `services/lgdb_backfill_lof_minute.py`（独立脚本，不挂调度）：

- **symbol 池**：从 `instruments_etf` 取基金码段（160/161/162/163/164/165/166/167/168/169/
  180/501/502/506/508），383 只
- **写入目标**：`data/kline_etf_minute`（**不是** `kline_minute` —— LOF 已并入 ETF 维表，
  写股票表会被 `resolve_asset_type` 判成 stock 后读不到）
- **单位**：LGDB `volume` 是**股** → `÷100` 转**手**；`amount` 元原样
- **幂等**：复用 `kline_sync._write_minute_partition`（读旧→concat→unique(symbol,datetime)
  →原子写），已有 `source=gtimg` 行不被覆盖

**执行结果**：

```
标的 383 只, 日期 78 天 (2026-06-24 ~ 2026-10-10)
[1/78] 20260624: rows=... symbols=...
...
完成: 读 5,652,646 行, 写 5,652,646 行, 总耗时 69.1s
```

补 10-12/10-13 两天后，`kline_etf_minute` 从 **9 分区 → 83 分区**
（2026-06-24 ~ 2026-10-26），LOF 行数合计 **6,437,028**。

**注意**：LOF 低流动性，单日 242 根里常有 60+ 根 volume=0（零成交），这是真实情况
不是数据缺陷（同参数 510300/600519 都是 240/242 非零）。

### 16.4 验证

| 项 | 结果 |
| --- | --- |
| 新增测试 | `tests/test_gtimg_realtime.py` 8 例（单位制 / 零价丢弃 / 短行忽略 / pct 推导 / 分批 / 单批失败隔离 / 无法映射跳过 / 北京时间戳） |
| 全量后端 | **3107 passed, 8 skipped, 1 xfailed**（138s） |
| realtime | `etf_symbol_count` **0 → 2085** |
| ETF enriched | `kline_etf_enriched/date=2026-10-26` **2036 行**，501225 close=3.414 / 510300 close=4.143 有价有量 |
| LOF 分钟K | API `?symbol=501225.SH&date=2026-10-13` → **242 行**，source=lgdb |

### 16.5 回滚

- realtime：`preferences.realtime_pull_etf` 改回 `False`（不改代码即回退）
- LOF 分钟：删 `data/kline_etf_minute/date=2026-06-24` ~ `date=2026-10-13` 分区

### 16.6 遗留

- **北交所分钟K 在 LGDB 停更**：`920000` 最新 `20260120`（停 9 个月），桥 3021 对该代码返空
- **ETF 分钟历史仍缺 2025-01-02 ~ 2026-06-23**：LGDB 里 ETF 从 2025-01-02 就有，
  本次只补了 LOF。要补 ETF 用 `--what etf --start 2025-01-02 --end 2026-06-23`
  （数据量约 2000 只 × 370 天，预计 10~15 分钟）
- **`full_minute` 每轮 295 秒返回空**（§16 之前就存在），每天白烧 25 分钟，未查

## §17 full_minute 空转 295s 修复（2026-10-26）

### 17.1 现象

`data/backend.log` 每 5 分钟一条，全天不停：

```
全量分钟[全天修复] 本轮返回空数据: 1 请求, 取数 294995ms
全量分钟[全天修复] 本轮返回空数据: 1 请求, 取数 295517ms
全量分钟[全天修复] 本轮返回空数据: 1 请求, 取数 295496ms
```

**每天白烧 ~25 分钟 CPU + 上万次 HTTP 请求，拿到 0 行。**

### 17.2 根因

`full_minute_data_provider = lgdb`，而 **LGDB 的当日分钟K 是盘后才入库的**：

| 日期 | `分钟k:600519:<day>*` |
| --- | --- |
| 2026-10-22 | 242 条 |
| 2026-10-23 | 242 条 |
| **2026-10-26（当日盘中）** | **0 条** |

`GenericHTTPProvider.get_intraday_batch()` 用「当日 00:00 → 现在」窗口，
**盘中查当日恒为空**。但它仍无条件遍历全市场：

```
5889 只 ÷ batch=20 = 295 批 × rpm=60 限速 ≈ 295s
```

这就是 295 秒的来源 —— 请求数不多（日志显示 1），耗时全在限速等待上。

### 17.3 修法

`get_intraday_batch` 先探一个标的（`_has_intraday_rows`），当日窗口确实没数据
就直接返回带 schema 的空帧：

```python
if symbols and not self._has_intraday_rows("full_minute", symbols[0], start, end):
    logger.info("custom full_minute: 上游当日(%s)无分钟数据, 跳过全市场拉取", end.date())
    return pl.DataFrame(schema=self._MINUTE_SCHEMA)
```

**探针异常一律按「有数据」处理** —— 探针只用于省掉明显空转，不得因自身失败丢真实数据。

### 17.4 实测

| 场景 | 修改前 | 修改后 |
| --- | --- | --- |
| 全市场 5889 只（盘中无数据） | **295s**，0 行 | **0.010s**，0 行 |
| 100 只（盘中无数据） | ~5s，0 行 | **0.011s**，0 行 |
| 探针 10-23（有数据） | — | `True` → 正常走全量 |
| 探针 10-26（盘中） | — | `False` → 短路 |

### 17.5 测试

新增 `tests/test_custom_intraday_batch_empty_shortcut.py` 6 例：
探针空即短路（断言**只发 1 次请求**）/ 探针有数据走全量 / 探针异常按有数据 /
空标的池不探测 / `_has_intraday_rows` 正反两态。

既有 `test_custom_intraday_batch_window.py` 3 例（北京墙钟窗口）不受影响。
全量后端 **3113 passed, 8 skipped, 1 xfailed**。

### 17.6 遗留（未改）

`full_minute` 指向 LGDB 在语义上仍是错的 —— 它是**盘后源**，做不了「盘中全量修复轮」。
本次只是让空转变快，没有让它变得有用。真正的选择是：

1. **保持现状**：盘中每 60s 探一次空、盘后由别的链路补（当前 `kline_minute` 靠 gtimg
   `intraday_persist` 写入，与本服务无关）
2. **关掉 `minute_refresh_enabled`**：既然 gtimg 盘中落盘已覆盖，这个服务是重复路径
3. **给 gtimg 写一个 `full_minute` provider**：真正能供盘中全量分钟K

未改配置，留待决策。

### 16.7 ETF 分钟历史回补完成（2026-10-26 12:07）

§16.6 遗留项「ETF 分钟历史仍缺 2025-01-02 ~ 2026-06-23」已补完：

```
标的 1769 只, 日期 384 天 (2025-01-02 ~ 2026-06-23)
完成: 读 107,250,658 行, 写 107,250,658 行, 总耗时 1396.5s (23 分钟)
```

`kline_etf_minute` 最终状态：

| 指标 | 值 |
| --- | --- |
| 分区数 | **437**（2025-01-02 ~ 2026-10-26） |
| 总行数 | **117,138,678**（ETF 110,689,243 / LOF 6,449,435） |
| 磁盘 | **799 MB** |

**API 验证**（`/api/kline/minute?symbol=510300.SH`）：

| 日期 | 行数 | 首根 |
| --- | --- | --- |
| 2025-01-02 | 240 | close=3.828 |
| 2025-06-03 | 240 | close=3.761 |
| 2026-06-23 | 241 | close=5.079 |

无数据的日期为空档（节假日 / 上游未收录），脚本打印「无数据」后跳过，不写空分区。

## §18 撤销重复实现：ETF 实时改用 LGDB 桥的 /realtime（2026-10-26）

### 18.1 我犯的错

§16 里我为「fuyao 快照不含 ETF」新增了 `services/gtimg_realtime.py`，**直连** `qt.gtimg.cn`。
写之前没查 `lgdb-tsp-bridge`（跑在 NAS `10.10.10.10:3021`，代码不在本仓库）——而桥的
`/realtime` **主源本来就是腾讯 gtimg**（v1.3.0 / 2026-10-14 起，已跑 12 天）。

结果是同源重复实现，且我那份**少做了桥已修过的坑**：

| 能力 | 桥（已修） | 我的 `gtimg_realtime.py` |
| --- | --- | --- |
| 科创板 688/689 volume 是「股」非「手」 | ✅ v1.3.2 修过 | ❌ **没做** |
| 批量上限 | 500 只/批 | 500 只/批（重复实现） |
| 缓存 | 60s 进程缓存 + 在途共享 | 无 |
| 字段归一 | `ts_code`/`vol`/`amt`/`pct` | 自己解析 `~` 分隔 |

### 18.2 处置

| 动作 | 内容 |
| --- | --- |
| **删除** | `services/gtimg_realtime.py` + `tests/test_gtimg_realtime.py` |
| **改调用** | `quote_service._fetch_etf_realtime_gtimg()` → `_fetch_etf_realtime_via_bridge()` |
| **实现方式** | 走 `custom.get_provider("lgdb").get_realtime()`，即 `lgdb.yaml` 的 `realtime` 数据集（`GET 10.10.10.10:3021/realtime`），按 `instruments_etf` 维表过滤出 ETF/LOF 段 |
| **文档** | `docs/data-structure.md` §三 适配层补「桥在哪/端点表/已修版本/`minute` vs `full_minute` 同端点」，并在 §一 更新 ETF 实时覆盖 |

### 18.3 实测对比

| 指标 | 我的直连（§16） | 桥 `/realtime` |
| --- | --- | --- |
| ETF/LOF 命中 | 2085 / 2152 | **1984 / 2152** |
| 桥/接口返回总量 | 2085（只请求 ETF 表） | 7745（全市场，含股票） |
| 单轮耗时 | 1.56s | **9.5~9.8s** |
| ETF 段覆盖 | 1769→约 1681 | 1681 / 1769（缺 88 只停牌） |
| LOF 段覆盖 | — | 303 / 383（缺 80 只停牌） |

**缺的 168 只已核实是 gtimg 本身返回 `last=0.000 prev=0.000` 的停牌/未上市标的**
（如 `158015.SZ` 红利质量ETF银华），不是桥的缺陷，也不影响 etf_symbol_count。

### 18.4 代价与取舍

桥路径单轮 **9.5s**（fuyao 股票 1.1s + 桥 ETF 9.5s ≈ 10.6s），而原直连是 1.56s。
若 `realtime_quotes_enabled=true` 且轮询间隔 6s，单轮超过间隔会退化为「跟随完成节奏」。
可接受的缓解：桥侧 60s 进程缓存（同一轮多次调用命中缓存）。

**取舍理由**：宁可慢一点，也不要维护两份同源实现 + 少一个已修的单位坑。

### 18.5 顺带关闭 minute_refresh

`minute_refresh_enabled` 改回 `false`（上游默认）。原因见 §17：
`full_minute` 指向 LGDB，而 LGDB 当日分钟K 盘后才入库，盘中修复轮恒空。
关闭后 `is_healthy()` 恒 False，`/api/kline/minute` 的 `prefer_local` 回到保守补拉，
不再出现「服务自称健康但没写数据」的虚假状态。**官方代码保留不删**，只关开关，
随时可开回，上游升级无冲突。

**状态验证**（重启后 `/api/settings/minute-refresh/status`）：

```
enabled=false, running=true, healthy=false, gate_reason="disabled", rounds=0
```

### 18.6 测试

删除 `tests/test_gtimg_realtime.py`（8 例，随模块一起废弃）。
`quote_service` 新方法为薄封装（取 provider → 过滤维表），无新增单测；
生产路径已用真实桥实测验证（1984 条 / 9.79s）。

## §19 股票分钟K 落盘与实时行情解耦（2026-10-26）

### 19.1 事故现象

2026-10-26 13:03 盘中检查，两张分钟表新鲜度不一致：

| 表 | 最新时间 | 覆盖 |
| --- | --- | --- |
| `kline_etf_minute` | **13:03:00** ✅ | 2052 只 |
| `kline_minute`（股票） | **11:30:00** ❌ | 停在整个上午 |

同一条链路、同一个 gtimg 源、同一个 5 分钟 tick，ETF 在更新而股票停了。

### 19.2 根因：股票池错误耦合实时行情

```python
# intraday_persist.py 原实现
stock_symbols: list[str] = []
if buffer is not None:
    stock_symbols = list(buffer._bars.keys())   # ← 来自 quote_service 实时轮询
```

`intraday_buffer._bars` 的生产者是 `quote_service`（每轮全市场快照后 `update()`）。
实时行情一关（`realtime_quotes_enabled=false`），buffer 不增长 → `stock_symbols` 为空
→ `_fetch([], "股票")` 立即返回 → **股票段整段被跳过**。

而 ETF 池子一直是从维表取的，所以不受影响：

```python
etf_inst = repo.get_etf_instruments()   # ← 全量 2152 只，不依赖 buffer
```

日志印证（13:02 那轮只有 ETF 段）：

```
13:02:10  gtimg ETF 分钟拉取: ok=2084 failed=68 当日根=244317
13:02:11  ETF gtimg 落盘: rows=244317 symbols=2052 written=244317 failed=68
          ← 没有任何「股票 gtimg 落盘」行
```

**关键判断：取数链路 `gtimg mkline` 与实时行情毫无关系，纯属实现耦合。**

### 19.3 修法

股票池改为与 ETF 段同口径 —— 直接从 `instruments` 维表取全量：

```python
stock_inst = repo.get_instruments()
stock_symbols = stock_inst["symbol"].cast(pl.Utf8).to_list()
```

`intraday_buffer` **降级为纯兜底源**（gtimg 失败时用快照合成），不再决定拉哪些标的：

```python
# ② 股票兜底: buffer 快照合成
if buffer is not None and stock_failed:
    buf_all = buffer.dump_all()      # 实时关闭时为空 → 自然跳过
```

### 19.4 取舍

| | 原（buffer 池） | 新（维表全量） |
| --- | --- | --- |
| 实时开着 | 5215 只 | 5568 只 |
| **实时关闭** | **0 只（整段跳过）** | **5568 只** |
| 行为一致性 | 随开关悄悄变化 | **恒定可预测** |
| 额外代价 | — | 多拉约 353 只停牌标的（≈6% 请求） |

选维表全量的理由：**「行为可预测」比「省 6% 请求」重要** —— 本次 bug 的根源正是
「行为随实时开关静默变化」。

### 19.5 验证

| 项 | 结果 |
| --- | --- |
| 单测 | `test_intraday_persist_etf.py` 4 例（新增 2 例：**实时关闭仍落盘**、空 buffer 不产生兜底行） |
| 全量后端 | **3107 passed, 8 skipped, 1 xfailed**（129s） |
| 生产实测 | 14:07 检查：股票 13:00 后 **5568 只**，最新 14:03（实时开着）；ETF 同步更新 |

### 19.6 顺带发现（未修，需决策）

`boot_check()` 在档位判定失败时会**主动持久化**关闭开关：

```python
if not self.is_realtime_allowed():
    if preferences.get_realtime_quotes_enabled():
        self._save_enabled(False)      # ← 写真实 preferences.json
```

而 `pytest` 跑测试时会构造 fake `QuoteService`/`_FakeRepo` 走这条路径，
**测试日志会混进 `data/backend.log`，理论上也可能污染生产 preferences.json**。
本次排查中 13:00:37 的 `实时行情未启动` 就来自 `test_pipeline_capacity.py`。
建议后续给测试加配置目录隔离，未做。

## §20 LOF/ETF 日K 漏补修复：索引缓存过期 + 标的池缺 95 只（2026-10-26）

### 20.1 现象

`kline_etf_daily` 近期分区只数异常：

| 日期 | 只数 | 备注 |
| --- | --- | --- |
| 2026-10-21 | 1975 | 正常 |
| **2026-10-22** | **1699** | 缺 366 只（364 只 LOF） |
| 2026-10-23 | 2065 | "正常"，但实际仍缺 95 只 LOF |

### 20.2 两个独立根因

#### 根因 A：日期索引缓存是一次性快照，永不刷新

```python
# lgdb_backfill_lof_etf.py 原实现
def load_index():
    for p in [...]:
        if p.is_file():
            return json.loads(p.read_text())   # ← 只读，不校验时效
    raise SystemExit("缺少 LGDB 日期索引缓存")
```

`data/.cache/lgdb_daily_index.json` 由 `lgdb_daily_ext_backfill` 某次运行
`json.dump` 后**再也没更新过**，实测停在 **20261021**（mtime 10-21 23:31）。

而 `run()` 用这个索引反查「哪些 (code,date) 需要补」：

```python
for sym in syms:
    for ymd in code_days.get(code, []):      # ← 索引没有的日期 = 不存在
        if sym not in have.get(ds, ()):
            tasks.append((code, ymd))
```

**索引里没有 20261022 → 该日期永远不出现在 tasks → 静默漏补。**

同类受害者：`lgdb_quality_audit` / `lgdb_daily_ohlcv_backfill` / `lgdb_daily_ext_backfill`
都读这同一份缓存。

#### 根因 B：标的池来自 ext 表，缺 95 只仍在交易的 LOF

```python
syms = symbols_from_ext(data_dir, ETF_EXT)   # 只含 ext 表里出现过的标的
```

实测：LGDB `日k` 在 20261023 有 **379 只** LOF，本地只覆盖 **284 只**，差 **95 只**——
且这 95 只在 **10-20~10-23 每天都有数据**（不是停牌/退市）：

```
160105 南方积配LOF  160106 南方高增LOF  160119 500ETF联接LOF
160125 南方香港LOF  160128 南方金利定开  160211 国泰小盘LOF
160212 国泰估值LOF  160215 国泰价值LOF  160311 华夏蓝筹LOF
160314 华夏行业LOF  160416 石油基金LOF  160505 博时主题LOF  ...
```

它们从未进过 `kline_etf_daily_ext`，所以回补脚本永远看不到它们。

### 20.3 修法

| # | 改动 | 位置 |
| --- | --- | --- |
| A | `load_index(max_age_days=1)`：缓存 mtime 超过 1 天 → 用 LGDB 全表 keys 重建（~36s），**原子写回**（`.tmp` + `replace`） | `lgdb_backfill_lof_etf.py` |
| A | 缓存缺失/损坏也走重建（原来直接 `SystemExit`，盘后任务整体失败） | 同上 |
| A | 抽出 `_index_cache_path()` 便于测试注入 | 同上 |
| B | 把 95 只 LOF 补进 `instruments_etf`（名称取自 LGDB `日k` 行的 `name`） | 数据修复 |

**刻意不采用「缓存最新日 < 本地最新分区」当判据**：`kline_etf_daily` 的当日分区是
盘中由分钟聚合写入的（`intraday_persist._aggregate_minute_to_daily`），而 LGDB 当日
日K 盘后才入库——两者天然差一天，用它判定会导致**每次运行都重建**（36s）。mtime 判定
已足够（回补是盘后/手动任务，隔天缓存必然过期）。

### 20.4 执行结果

| 步骤 | 结果 |
| --- | --- |
| 重建索引 | 19,943,837 条 / 6,494 天（20000104 ~ **20261023**，原止于 20261021），35.7s |
| 补 10-22 缺失的 272 只（LGDB 有数据者） | 1699 → 1971 只 |
| 补 95 只 LOF 全历史日K | 333,688 行，**失败 0**，覆盖 5,444 个分区 |
| 补 4 天残留缺口 | 22,165 行 |

**最终覆盖（对齐 LGDB 索引）**：

| 日期 | 本地 | LGDB | 缺口 |
| --- | --- | --- | --- |
| 2026-10-20 | 7,611 | 7,594 | **0** |
| 2026-10-21 | 7,603 | 7,584 | **0** |
| 2026-10-22 | 7,612 | 7,592 | **0** |
| 2026-10-23 | 7,696 | 7,595 | **0** |

（本地行数略多于 LGDB 是因为含指数等非股票标的；关键是**缺口为 0**。）

ETF 维表：2152 → **2247** 只（LOF 383 → 478）。

### 20.5 验证

| 项 | 结果 |
| --- | --- |
| 新增测试 | `tests/test_lgdb_daily_index_staleness.py` **6 例**：新鲜复用不重建 / 过期重建 / 损坏重建 / 缺失重建 / **本地分区更新不触发重建**（锁住取舍）/ 空 keys 报错 |
| 全量后端 | **3112 passed, 8 skipped, 1 xfailed**（1 failed 为既有 flaky `test_run_all_second_run_orders_by_recorded_timings`，与本次无关） |
| 数据抽检 | `501225.SH` 10-22 close=3.582 / volume=69,439 / amount=25,350,000 ✓ |

### 20.6 备份与回滚

| 文件 | 备份 |
| --- | --- |
| `data/.cache/lgdb_daily_index.json` | `.bak-20261026`（199 MB，停在 20261021） |
| `data/instruments_etf/instruments_etf.parquet` | `data/.backup/instruments_etf-2152-before-lof95-20261026.parquet` |

### 20.7 遗留

`lgdb_quality_audit` / `lgdb_daily_ohlcv_backfill` / `lgdb_daily_ext_backfill` **仍读同一份
缓存但不做时效校验**，本次只修了 `lgdb_backfill_lof_etf` 的 `load_index`。若那三个脚本
在缓存过期后运行，仍会漏数据。建议后续把重建逻辑抽到共享模块，未做（遵循「尽量少动官方/
既有功能」原则，待确认后再统一）。

## §21 升级上游 v0.3.14 → v0.3.17（2026-10-26）

### 21.1 为什么要升

「项目本身在活跃演进，若官方方案已覆盖我们的外挂，应优先用官方、调整二开」。
升级前逐项核对，**v0.3.17 其实没有替代任何二开功能**（见 21.2），但带来了两个
**真实的并发写数据损坏修复**，而我们有两条分钟写入链路，风险高于上游默认配置。

### 21.2 官方 v0.3.17 新增 vs 我们的二开（逐项核对，零重叠）

| v0.3.17 新增 | 我们的对应外挂 | 是否替代 |
| --- | --- | --- |
| `api/guardian.py` / `backtest/guardian*.py` / `services/guardian_*` | — | 全新（策略守护，回测侧） |
| `api/lab.py` / `services/lab_schedule.py` | — | 全新（实验室调度） |
| `backtest/robust_optimizer.py` | — | 全新 |
| `services/minute_gaps.py` | `lgdb_minute_backfill` / `backfill_minute_from_lgdb` | **否**：上游只「检测」不「补齐」 |
| `services/mining_lock_admin.py` | — | 全新 |
| `app/logfile.py` | — | 日志方案重构（见 21.5） |

反向核对：`gtimg_minute` / `intraday_persist` / `lgdb_*`(12 个) / `s10_*` /
`moneyflow` / `stocksdk` / `week_review` / `trading_scripts` —— 上游 **0 处命中**。

### 21.3 冲突实况

事前用临时 clone 做了真实合并演练，结论：**1 个文件 / 1 个冲突块**。

> 修正：早前口头说的「25 个冲突文件」是错的 —— 那是「两边都改过的文件」清单，
> git 三段合并能自动处理其中 24 个。真实冲突只有 1 个。

冲突位置 `backend/app/api/kline.py` 的「本地分钟不完整怎么办」：

| 侧 | 逻辑 | 适用 |
| --- | --- | --- |
| 上游 | 返回已有行 `source="local_partial"` | **历史日期** |
| 我们 | 读实时快照累积的内存缓冲 `source="live"` | **当日** |

上游注释明确「当日盘中不适用」，正是我们补的位置 → **语义互补**。
解法按 `历史 partial → 当日 buffer → 兜底实时拉取` 顺序保留两侧。

### 21.4 升级带来的关键收益

```python
# kline_sync._atomic_write_parquet
- tmp = out.with_name(out.name + ".tmp")                    # 固定名，两个写者会撞
+ tmp = out.with_name(f"{out.name}.{uuid.uuid4().hex[:8]}.tmp")

# minute_refresh（读-改-写必须持锁，否则后写者以过期基底覆盖丢整批）
+ with self._repo._write_lock:
+     written = kline_sync._write_minute_partition(...)
```

**我们有 `intraday_persist`（二开）+ `minute_refresh`（官方，已关闭）两条链路，
并发写同一分区的风险比上游默认高。** 这两个修复是本轮升级的主要价值。

### 21.5 一个需要注意的副作用：日志路径变了

v0.3.17 新增 `app/logfile.py` 重构日志：**`data/backend.log` 不再生成**，
改由 launchd 重定向到 `data/tsp-stdout.log` / `data/tsp-stderr.log`
（后者已 353 MB，需留意轮转）。

排查日志时不要再 `grep data/backend.log`。

### 21.6 验证

| 项 | 结果 |
| --- | --- |
| 后端全量 | **3404 passed, 8 skipped, 1 xfailed**（升级前 3112） |
| 分钟专项 | `test_minute_routing` / `test_minute_gaps` / `test_minute_integrity_fixes` / `test_minute_refresh` **85 passed** |
| 前端类型 | `tsc --noEmit` 0 错误 |
| 前端构建 | `pnpm build` ✓ 13.92s |
| 冲突点实测 | `/api/kline/minute` 历史日 239 行 `source=local`、当日 241 行 |
| 页面 | `/` `/s10` `/data` `/screener` `/backtest` `/settings` 全部 200 |
| S10 新字段 | `slope`/`rank`/`in_pool` 正常返回，`momentum_pool` 有值 |
| 启动错误 | 18:00 后 **0 个 ERROR** |

### 21.7 过程

1. 备份：`/tmp/tsp-pre-upgrade-20261026-175311.tar.gz`
2. 提交今日改动（2 个 commit，工作区清零）
3. `git checkout -b upstream/v0.3.17` → `git merge v0.3.17`
4. 解冲突（1 处）→ `uv sync`（`uv.lock` 有变更）
5. 全量测试 + 前端检查 + 重启 + 端点实测

### 21.8 回滚

```bash
git checkout main          # 回到升级前（1c496a7f / 3fd8502d）
pnpm build                 # 重建升级前前端
launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp
```

备份 tar 包含升级前全部源码（不含 data）。

## §22 调度时序后移：LGDB 18:00 + TSP 管道 19:00 / 复盘 19:30（2026-10-26）

### 22.1 触发原因：一次手工重跑暴露的时序倒置

2026-10-26 16:30 的 LGDB 定时同步 **彻底失败**：

```
[16:58:38] sync finished: stalled after 3 retries with NO dir completed
[16:58:47] orchestrator done rc=6
```

而 **18:14 手工重跑一次就成功了**（`rc=0`，`data1`/`data2` 都 COMPLETE，
`delta=+1.9MB` 真实下载）。同一套代码、同一台机器，只差约 1 小时 45 分钟。

**结论：上游当日数据约 18:00 之后才可用，16:30 的定时太早。**

### 22.2 历史证据（近 7 天完成时间）

| 日期 | 启动 | 完成 | 结果 |
| --- | --- | --- | --- |
| 10-22 | 16:30 | 16:40 | ✅ 10 分钟 |
| 10-23 | 16:30 | 17:05 | ✅ 35 分钟 |
| 10-25 | 16:30 | 16:54 | ⚠️ rc=0 但 3 次重试全空跑 |
| **10-26** | 16:30 | 16:58 | ❌ **rc=6** |
| **10-26 手工** | **18:14** | **18:39** | ✅ **rc=0，data1+data2 完成** |

16:30 处于「部分日子够用、部分日子太早」的边缘。

### 22.3 重试机制原来不够

原策略（`stockdb_sync_v5.py`）：

```
policy: idle 10x30s => retry (max 3, gap 60s); hard downtime cap 60 min
```

| 参数 | 原值 | 含义 |
| --- | --- | --- |
| `IDLE_POLLS` | 10 × 30s | 连续 5 分钟无字节增长即判定停滞 |
| `STALL_RETRIES` | **3** | 最多重试 3 次 |
| `RETRY_GAP` | **60s** | 重试间隔 |
| `MAX_DOWNTIME` | 60 min | stockdb 停机硬上限 |

**总覆盖窗口 ≈ 20 分钟**，远不足以等到 18:00 之后的上游数据。

### 22.4 改动

#### LGDB 侧（Windows `D:\stockdb\stockdb_sync_v5.py`）

| 常量 | 原值 | 新值 | 理由 |
| --- | --- | --- | --- |
| `STALL_RETRIES` | 3 | **6** | 窗口 20 → 50 分钟 |
| `RETRY_GAP` | 60 | **300** | 间隔拉到 5 分钟，契合上游「晚到」特性 |
| `MAX_DOWNTIME` | 60 min | **75 min** | 新总窗口 65 分钟，60 分钟硬上限会先触发导致重试无效 |

新总窗口 = `5 + 6×(5+5) = 65 分钟`，落在 `MAX_RUNTIME(90min)` 与 `MAX_DOWNTIME(75min)` 之内。

计划任务触发：`16:30` → **`18:00`**（`StartBoundary=2026-10-27T18:00:00`）。
18:00 启动 + 65 分钟窗口 → 最晚 19:05 仍在重试。

**备份**：`D:\stockdb\stockdb_sync_v5.py.bak-20261026`（20,496 字节，改动前）。

#### TSP 侧（`data/user_data/preferences.json`）

| 项 | 原值 | 新值 |
| --- | --- | --- |
| `pipeline_schedule` | 15:35 | **19:00** |
| `review_schedule` | 15:40 | **19:30** |

### 22.5 新时序

| 任务 | 时间 | 说明 |
| --- | --- | --- |
| `instruments` | 09:10 | 盘前维表同步 |
| `depth` | 15:02 | 五档盘口 |
| **LGDB 同步** | **18:00** | Windows 任务，重试窗口至 19:05 |
| **TSP 盘后管道** | **19:00** | LGDB 启动后 60 分钟 |
| **TSP 复盘** | **19:30** | 管道后 30 分钟 |

### 22.6 验证

| 项 | 结果 |
| --- | --- |
| 脚本语法 | `ast.parse` OK，CRLF 未破坏（LF 548 行） |
| 常量回读 | `STALL_RETRIES=6` / `RETRY_GAP=300` / `MAX_DOWNTIME=75*60` |
| Windows 任务 | `下次运行时间: 2026/10/27 18:00:00` |
| TSP 调度器日志 | `pipeline@19:00`、`scheduled_review enabled @19:30 mon-fri` |
| preferences 复核 | `{'hour': 19, 'minute': 0}` / `{'hour': 19, 'minute': 30}` |

### 22.7 回滚

| 文件 | 回滚方式 |
| --- | --- |
| `stockdb_sync_v5.py` | 覆盖回 `stockdb_sync_v5.py.bak-20261026` |
| Windows 任务时间 | `Set-ScheduledTask` 改回 `2026-10-27T16:30:00` |
| TSP 调度 | `set_pipeline_schedule(15, 35)`；`review_schedule` 改回 `15:40` |

### 22.8 遗留

`data1`/`data2` 完成后，主目录 `data` 始终 `verify -> not-complete` 且零增长，
同步程序自判为 `no_new_data`（不是错误）。**推测 `data` 是基础/历史目录，不参与
每日增量**，但未验证其具体语义。若后续发现该目录确实需要更新，需另行排查。

## §23 LGDB 写路径修复（2026-10-26）

### 23.1 问题

所有写 LGDB 的脚本（`collect_nav_morning` / `collect_margin` / `collect_remote_aux` /
`akshare_collect`）长期静默失败，症状：

```
LgdbError: LGDB SSH exit=255 host=fnos-z5 op=mset:
ssh: Could not resolve hostname fnos-z5
```

以及更早的：

```
LgdbError: LGDB SSH exit=1 host=fnos-z5 op=mset:
ModuleNotFoundError: No module named 'stockdb'
```

### 23.2 根因：`lgdb_client.py` 两个默认值都是错的

| 常量 | 原默认值 | 问题 | 正确值 |
| --- | --- | --- | --- |
| `LGDB_SSH_HOST` | `fnos-z5` | 该 ssh 别名 2026-10-24 被用户重命名为 `fnos`（HostName `10.10.10.10`），旧名解析失败 | **`fnos`** |
| `LGDB_SDK_DIR` | `/vol1/1000/data/digital/stockdb/pybao` | 该目录下只有 **Windows 版** `3.14t+stockdb.pyd`（PE32+），NAS 是 Linux、python3 无法 import | **`/vol1/1000/appdata/stockdb/pybao`** |

**SDK 路径实测确认**：

```
$ file /vol1/1000/appdata/stockdb/pybao/stockdb.abi3.so
ELF 64-bit LSB shared object, x86-64, version 1 (SYSV), stripped
```

> 注：changelog §15 曾记录正确路径为 `/vol1/1000/data/projects/stockdb/pybao`，
> 该目录现已不存在（`No such file or directory`），实际位置是 `appdata`。

### 23.3 连带问题：trading venv 缺 polars

`collect_nav_morning._write_local_nav()` 用 polars 写 `data/fund_nav/part.parquet`，
而 `scripts/trading/.venv` 从未装过 polars：

```
$ scripts/trading/.venv/bin/python -c "import polars"
ModuleNotFoundError: No module named 'polars'
```

**后果**：即使 LGDB 写成功，本地净值表也永远不更新（S10 溢价一直用 10-20/10-21 的旧净值）。

### 23.4 改动

| # | 改动 | 文件 |
| --- | --- | --- |
| 1 | `LGDB_SSH_HOST` 默认 `fnos-z5` → `fnos` | `scripts/trading/scripts/lgdb_client.py` |
| 2 | `LGDB_SDK_DIR` 默认 → `/vol1/1000/appdata/stockdb/pybao` | 同上 |
| 3 | 注释修正（`fnos-z5 pybao` → `NAS pybao`） | `scripts/trading/scripts/lgdb_writer.py` |
| 4 | **trading venv 安装 polars 1.44.1**（对齐 backend 版本） | `VIRTUAL_ENV=scripts/trading/.venv uv pip install "polars==1.44.1"` |

**polars 版本必须对齐**：先装了 2.1.0，与 backend（1.44.1）不一致会导致 parquet
读写兼容风险，已回退到 1.44.1。

### 23.5 验证

**A. 不带环境变量（用新默认值）读写删全通**：

```
默认 SSH: fnos
默认 SDK: /vol1/1000/appdata/stockdb/pybao
len(日k) = 19951433
资金流水 set OK → 读回正确 → delete OK
```

**B. 四个脚本实测**：

| 脚本 | 结果 |
| --- | --- |
| `collect_nav_morning` | `etf_nav: 写入 15 条`；本地 `part.parquet` **首次成功更新**（75 行 / 最新 2026-10-23） |
| `collect_margin` | `daily_margin: 写入 4 + 1 条` |
| `collect_remote_aux` | `✅ 采集完成 2026-10-26` |

**C. LGDB 各表最新日期恢复**：

| 表 | 行数 | 最新 |
| --- | --- | --- |
| 基金净值 | 85 | **2026-10-26** |
| 每日概念 | 1,468 | **2026-10-26** |
| 每日板块 | 450 | **2026-10-26** |
| 每日两融 | 8 | 2026-10-23 |
| 每日龙虎榜 | 304 | 20261020 |
| **资金流水** | **0** | **空（表已建好，从未写入）** |

**D. 后端全量测试**：3404 passed, 8 skipped, 1 xfailed。

### 23.6 遗留：`资金流水` 表空着

表结构已完整（`lgdb_schema.py:189`）：

```
主键: (date, seq)
字段: trade_date / code / name / action / qty / price / amount / fee /
      cash_balance / position_balance / market / source / updated_at
```

**这就是「同花顺导出 Excel → 入库」的正确目标表**，比已废弃的 DuckDB 方案好：
服务在跑、表已建、写入工具现成、与 TSP 读取链路天然集成。

下一步需：①用户导出一份今日成交 Excel 作为解析样本；②写 `import_trades.py`。

### 23.7 回滚

`git checkout scripts/trading/scripts/lgdb_client.py scripts/trading/scripts/lgdb_writer.py`
（备份副本在 `/tmp/lgdb_client.py.bak`）。polars 可 `uv pip uninstall polars` 移除。

## §24 交易流水入库：同花顺「历史成交」→ LGDB `资金流水`（2026-10-27）

### 24.1 数据源选型（三份导出对比）

同花顺「查询」下有三个可导出的表，实测对比后选了「历史成交」：

| | 交割单 | 历史委托 | **历史成交（选用）** |
| --- | --- | --- | --- |
| 记录数 | 929 | 1494 | **877** |
| 成交时间 | ❌ 只有交收日 | ✅ 精确到秒 | ✅ **精确到秒** |
| 费用明细 | ✅ 手续费/印花税/过户费 | ❌ | ✅ **手续费/印花税/其他杂费** |
| 资金余额 | ✅ | ❌ | ✅ |
| 撤单信息 | ❌ | ✅ | ❌ |
| 主键唯一性 | ❌ 合同号 35 个重复 | ❌ 合同号 129 个重复 | ✅ **日期+时间+成交编号** |

**淘汰交割单的两个理由（实测）**：

1. **`股票余额` 列记录的是「该笔卖出之前」的持仓**，不是成交后余额。
   159732 一天三笔卖出，该列依次是 `9900 → 5000 → 0`（都是卖出前），
   拿它算当前持仓会把 2025 年就清仓的标的当成还持有。
2. **合同编号跨标的重复**（如 `M100000876` 同时出现在 159985 和 000988），
   不能做主键。

**淘汰历史委托的理由**：合同号重复 129 个，比交割单更严重；且无费用列。

### 24.2 主键设计

```
seq = {成交日期}{成交时间}{成交编号}
```

**为什么不能只用成交编号**：实测 877 条真实成交里有 **10 个成交编号重复**，
全部出现在「通用回购逆回购」（同一编号跨两天出现）。加日期+时间后全局唯一。

金自来（132001）跳过 —— 券商闲置资金自动理财，每天几十条「报价回购买入/终止」。

### 24.3 字段口径

| Excel 列 | → `资金流水` | 说明 |
| --- | --- | --- |
| 成交日期 | `date` / `trade_date` | **成交日**，不是交收日（T+1） |
| 证券代码 | `code` | 资金类流水无代码 → 填 `CASH` |
| 操作 | `action` | **历史成交写「买入/卖出」，交割单写「证券买入/证券卖出」，API 两种都认** |
| 成交数量/均价/金额 | `qty`/`price`/`amount` | |
| 手续费+印花税+其他杂费 | `fee` | 三列独立，不重复计佣金 |
| 资金余额 | `cash_balance` | 可画资金曲线 |
| — | `position_balance` | 本表无此列，**置 0 不伪造** |

### 24.4 新增文件

| 文件 | 说明 |
| --- | --- |
| `scripts/trading/scripts/import_trades.py` | 导入器，支持 `--dry-run` / `--keep-jzz` |
| `backend/app/api/trades.py` | 4 个只读端点（见 24.5） |
| `docs/samples/ths_trades_sample.xls` | 样本文件，供以后改解析时对照 |

### 24.5 API

| 端点 | 用途 |
| --- | --- |
| `GET /api/trades/health` | 表连通性 + 行数/天数/日期范围 |
| `GET /api/trades` | 列表，支持 `start`/`end`/`code`/`action`/`include_cash`/`limit` |
| `GET /api/trades/summary` | 按标的汇总买卖次数/数量/金额/费用 |
| `GET /api/trades/positions` | **当前持仓（买卖净额法）** |

**持仓口径（重要）**：买 − 卖 = 持仓，没卖完的继续持有。**不用 `股票余额` 列**
（语义见 24.1）。成本用加权买入均价推算，不含手续费，仅供参考。

### 24.6 实测结果

```
资金流水: 877 条 / 326 个交易日 / 2024-10-21 ~ 2026-10-26

当前持仓 2 只，合计成本 27,315.56，资金余额 29,760.01
  603629  利通电子     200 股   成本 84.2678   最后 2026-10-26
  159558  半导体E    11,000 股   成本 0.9511    最后 2026-10-09
```

**603629 独立验算**（按日期升序逐笔推演）：最终 200 股、均价 84.32，与 API 一致。

### 24.7 遗留

- 前端暂无页面展示（API 已可用）。
- `import_trades.py` 未接入定时任务 —— **导出需人工操作**，暂不自动化。
- 交割单的 `资金余额` 与历史成交的 `cash_balance` 口径可能有差异（前者含金自来），
  画资金曲线时需注意。

---

## §25 升级上游 v0.3.17 → v0.3.19（2026-10-27）

### 25.1 升级跨度与内容

上游 v0.3.17 之后发了 **v0.3.18 / v0.3.19** 两个版本，`upstream/main` 只比 v0.3.19
多 1 个 CI 修复（`b7549521 fix(ci): sync_versions.py 在 Windows runner 崩溃`），
不涉及运行时代码，故按 **v0.3.19** 合并。

跨度 31 个 commit、126 个文件、+11429/-380 行。6 个功能簇：

| 簇 | 内容 |
| --- | --- |
| 仓位策略 | `backtest/position_sizing.py` + `position_policies.py` + `api/position_policies.py` + `PositionPoliciesPanel.tsx`；回测「买入权重 → 自定义策略」 |
| 策略包 | `services/strategy_bundle.py`；导出/导入 `.zip`（依赖闭包 + 调参 + 信号/因子定义） |
| 模拟盘绑定即评估 | `strategy/paper_watch.py`；账户绑定策略即注入合成监控规则 |
| 配置备份迁移 | `services/config_backup.py` + `api/config_backup.py` + `Backup.tsx`；18 类 ZIP |
| 统一定义目录 | `app/definitions.py`（`JsonDefinitionStore`）+ `api/definitions.py` + `DefinitionPicker.tsx` |
| 因子/回测提速 | `feature_deps.py`（AST 依赖推导）、`factors/materialize_cache.py`、`factors/py_expr.py`、矩阵共享编码 |

4 条官方缺陷修复：#513 版本单源、#514 symbol 级判坏修数据、#515 TdxQuant Key 熔断、
#516 内存可观测 + 双上限、#517 盘中快照有界重试。

### 25.2 官方新增 vs 我们的二开（逐项核对，零替代）

| v0.3.19 新增 | 我们的对应外挂 | 是否替代 |
| --- | --- | --- |
| `strategy/lots.py` 改走 `JsonDefinitionStore` | `scripts/trading/scripts/sync_positions_to_lots.py` | **否**：接口签名不变，只是持久化收口 |
| `services/config_backup.py`（18 类配置 ZIP） | `lgdb_backfill_*` / `s10_*` 数据脚本 | **否**：官方备的是**配置**，不碰 kline/分区 |
| `services/repair_daily.py` + `data_integrity` symbol 级修复 | `intraday_persist` / LGDB 回补 | **否**：上游修 `kline_daily` 快照缺口，我们的 ETF/LOF 走 LGDB |
| `factors/py_expr.py`（表达式级 Python） | — | 全新 |
| `strategy/feature_deps.py`（AST 列依赖推导） | — | 全新 |

反向核对：`api_gateway.py` / `api/kline.py` / `instrument_sync` / `index_sync` /
`intraday_persist` / `api/trades.py` / `scripts/trading/**` —— 上游 **0 处改动**
（`quote_service.py` 仅 +10/-2 行，为模拟盘事件分流，不改实时行情取数链路）。

### 25.3 冲突实况：0 个

```bash
git merge --no-commit --no-ff v0.3.19
→ git diff --name-only --diff-filter=U   # 空
```

「两边都改过的文件」只有 2 个，且都是追加式改动，自动合并无歧义：

| 文件 | 我们的改动 | 上游的改动 |
| --- | --- | --- |
| `backend/app/main.py` | +2 行注册 `trades.router` | +3 个新 router（definitions/position_policies/config_backup）+ paper_watch 启动钩子 |
| `docs/features.md` | +3 行 S10/交易流水说明 | +12 行新功能说明 |

> 沿用 §21.3 的结论：**别把「两边都改过的文件」当冲突**，必须实跑 `git merge`。

### 25.4 工作区未提交改动的处理（踩坑）

升级时工作区有 9 个未提交文件（交易流水前端页 + ① `api/trades.py` 调整），其中
3 个与上游改动重叠（`Layout.tsx` / `api.ts` / `queryKeys.ts`），`git merge` 会直接
拒绝：`error: Your local changes to the following files would be overwritten by merge`。

处理顺序（**必须先备份**，见红线）：

1. `tar czf /tmp/tsp-pre-upgrade-<ts>.tar.gz`（排除 data/node_modules/.git，596MB）
2. 另有 `/tmp/wt_*` 逐文件副本
3. `git stash push -u -m "pre-upgrade-v0.3.19-wip"`
4. merge → 跑测试 → `git commit`
5. `git stash pop` → 确认 9 个文件全部还原

**本次 stash 首次调用报了 `index.lock` 假错**，重试即成功（真实状态以 `git status`
为准，别被上一条命令的陈旧输出误导）。

### 25.5 验证结果

| 项 | 结果 |
| --- | --- |
| 冲突文件数 | 0 |
| 后端测试 | **3579 passed** / 8 skipped / 1 xfailed（升级前 3404 passed） |
| 版本一致性 | `sync_versions.py --check` → v0.3.19 三处一致 |
| 前端类型检查 | `npx tsc --noEmit` → 0 错误 |
| 前端构建 | `pnpm build` ✓ |
| 服务重启 | 12s 起，`/health` → `version: 0.3.19` |
| 启动日志 | `paper watch synced at startup: 0 strategies`，20:16 后 0 ERROR |
| 二开端点 | `/api/trades/health` 877 条、`/api/s10/premium` 200、`/api/lots` 200 |
| 上游新端点 | `/api/backtest/position-policies` 200、`/api/config-backup/export` 返回 ZIP |
| 开放面契约 | Token 调 `/api/s10/premium` **200**、`/api/s10/config` **403**（红线未破） |

> `/health` 现在多了 `memory` 字段（上游 #516）。注意 **`/api/health` 走前端 SPA 兜底、
> 返回 HTML**，探活要用根路径 **`/health`**。

### 25.6 新增可用的官方能力（后续可直接复用）

- **配置备份** `GET /api/config-backup/export` —— 多设备迁移，18 类配置打 ZIP。
- **仓位策略** `GET /api/backtest/position-policies` —— 自定义资金分配规则，写入
  `data/user_data/position_policies/*.py`，与 `app/backtest/position_sizing.py` 契约对齐。
- **统一定义目录** `GET /api/definitions` —— 信号/因子定义的统一读面。
- 以上均**未**加入开放面 `_RULES`（公开暴露属管理面决策，需单独评审）。

### 25.7 遗留

- 临时验证 Token（`tmp-gateway-verify-20261027`）已吊销，记录仍留在
  `data/user_data/api_tokens.json` 中（`revoked: true`），可忽略。
- 创建 token 时若传错 `data_dir` 会套出 `data/user_data/user_data/` 目录 ——
  写库脚本一律用 `from app.config import settings; settings.data_dir`。

---

## §26 开放面扩展：上游 v0.3.19 三个新 API + 新增 `write:config` scope（2026-10-27）

### 26.1 背景

v0.3.19 带来三个新 API 模块，初始**全部未加入** `_RULES`（Tier A 不可见）：
`definitions`（统一定义目录）、`position-policies`（仓位策略）、`config-backup`（配置备份）。
用户确认纯内网部署，决定按「读面全开、写面隔离」策略开放。

### 26.2 关键判断修正（记录一次论证失误）

初版论证用「与 `GET /api/strategies/{id}` 标准一致」来论证**不开**
`GET /api/backtest/position-policies/{id}` —— **这个前提是错的**。

实测纠正：`("GET", "/api/strategies", "read:analysis")` 是**前缀规则**，
匹配语义 `path == prefix or path.startswith(prefix + "/")` 使其连带命中
`/api/strategies/{id}`、`/api/strategies/{id}/source`（**完整策略源码**）、
`/api/strategies/{id}/bundle`（**策略包 ZIP**）。三条早在 2026-09-25
`7f628816`（0.3.2 开放能力版）就已在开放层，`EXPECTED_OPEN_ENDPOINTS` 里明确标注
「与 /source 同敏感级，同为开放层」。

用只读 Token 实测确认：`GET /api/strategies/active_limit_gene/source` → **200，
返回 3187 字节完整 Python 源码**。

因此 `GET /api/backtest/position-policies/{id}`（回显用户代码）**应开**，
与既有读面标准一致。**教训：论证前先 `required_scope()` 实跑，别靠规则表字面读。**

### 26.3 新增 scope `write:config`

`write:ext` 的语义是「程序化写扩展数据**行**」；本次要开的两类写是
「写**代码**（保存仓位策略即 `exec` 执行）」与「写**配置与明文密钥**（备份导入）」，
量级差一到两个数量级，不能共用一个 scope。

```python
# app/services/api_tokens.py
+    "write:config",
```

前端 `ApiTokens.tsx` 的 `SCOPES` 同步新增，并补充 `read:analysis` 的说明文案。

### 26.4 规则表变更（11 条，全部全路径）

```python
# read:analysis — 读面（与 /source、/bundle 同级）
("GET",  "/api/definitions", "read:analysis"),
("POST", "/api/definitions/smoke", "read:analysis"),            # 只编译不落盘
("GET",  "/api/backtest/position-policies", "read:analysis"),
("GET",  "/api/backtest/position-policies/templates", "read:analysis"),
("POST", "/api/backtest/position-policies/validate", "read:analysis"),  # 不落盘
("GET",  "/api/backtest/position-policies/", "read:analysis"),  # 动态段, 仅 GET
("GET",  "/api/config-backup/export", "read:analysis"),

# write:config — 写面
("POST",   "/api/backtest/position-policies", "write:config"),
("DELETE", "/api/backtest/position-policies", "write:config"),
("POST",   "/api/config-backup/inspect", "write:config"),
("POST",   "/api/config-backup/apply", "write:config"),
```

**两条动态段规则的分工要点**：`GET "/api/backtest/position-policies/"`（带尾斜杠）
只命中子路径；`POST "/api/backtest/position-policies"`（无尾斜杠）同时命中
列表端点与 `validate` —— 因 `validate` 的**读规则排在写规则之前**，顺序敏感
使其正确归到 `read:analysis`。删改规则顺序会让 `validate` 误升为 `write:config`。

### 26.5 验证结果

单元层（`tests/test_api_gateway.py` 新增 20 条断言，含正反向）：

| 端点 | 期望 | 实测 |
| --- | --- | --- |
| `GET /api/definitions` | `read:analysis` | ✓ |
| `POST /api/definitions/smoke` | `read:analysis` | ✓ |
| `POST /api/backtest/position-policies/validate` | `read:analysis` | ✓ |
| `GET /api/backtest/position-policies/up_abc` | `read:analysis` | ✓ |
| `POST /api/backtest/position-policies` | `write:config` | ✓ |
| `DELETE /api/backtest/position-policies/up_abc` | `write:config` | ✓ |
| `POST /api/config-backup/apply` | `write:config` | ✓ |
| `PUT /api/backtest/position-policies` | `None` | ✓ |
| `GET /api/backtest/position-policiesx` | `None`（不误伤） | ✓ |
| `POST /api/strategies/bundle/apply` | `None`（写源码仍关） | ✓ |

端到端（重启后真 Token 实测）：

| 场景 | 结果 |
| --- | --- |
| `read:analysis` Token：GET definitions / policies / templates / export | **200** |
| `read:analysis` Token：POST policies / apply | **403** |
| `read:analysis` Token：GET `/{id}` 回显代码 | **200** |
| `read:analysis` Token：DELETE `/{id}` | **403** |
| `write:config` Token：GET definitions / export | **403** |
| `write:config` Token：POST 保存实体策略 | **200** `{"ok":true}` |
| `write:config` Token：DELETE 删除 | **200** |
| 无 Token | **401** |

测试：后端 **3579 passed**（无回归）、`test_openapi_contract` 快照同步后通过、
前端 `tsc --noEmit` 0 错误。重启后 0 ERROR。

### 26.6 遗留与风险

- **`GET /api/strategies` 的前缀规则过宽**（连带放开源码与 bundle）。本次**未改动**——
  那是上游 0.3.2 定下的开放层，收紧属破坏性契约变更，需单独评审。已知风险：
  只读 Token 可拉全部策略源码。
- `position-policies` 的 POST 落盘即 `exec`，唯一防护是 AST 黑名单，上游注释明写
  「AST 名单不是真正的沙箱」。`write:config` 只能限制「谁」能调，不能提高「调用后」的安全性。
- 验证用临时 Token（4 个 `tmp-*`）已全部 `revoke_token` 吊销，记录留在
  `data/user_data/api_tokens.json` 中为 `revoked: true`；探针策略 `up_gwprobe` 已删除。

### 26.7 回滚方式

```bash
# 1. 还原规则表与 scope（本次改动仅 4 个文件）
git revert <本次 commit>
# 2. 重启生效（网关是进程内规则表，不重启不生效）
launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp
# 3. 确认回滚后仍 403
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8888/api/definitions   # 期望 401
```

改动面：`backend/app/services/api_gateway.py`、`backend/app/services/api_tokens.py`、
`backend/tests/test_openapi_contract.py`、`backend/tests/test_api_gateway.py`、
`frontend/src/pages/settings/ApiTokens.tsx`、本节文档。

---

## §27 新闻入扩展数据表 + lots 前缀修复（2026-10-27）

### 27.1 lots 前缀 bug（上游 v0.3.19 引入的隐含约束）

**症状**：`data/user_data/lots/pos_<symbol>.json` 文件内容完整、已落盘，但
`lots.load_all()` 与 `GET /api/lots` 均返回空 —— 文件被**静默忽略，零告警**。

**根因**：上游把 lots 收口到 `JsonDefinitionStore`：

```python
_LOT_STORE = JsonDefinitionStore(
    "user_data/lots", glob_pattern="lot_*.json", label="lot", normalize=normalize_lot
)
```

`load_all` 只认 `lot_*.json`，而 `save_one` 写的是 `{id}.json` ——
**写用 id、读只认 `lot_` 前缀**。影响面不止脚本：任何非 `lot_` 前缀 id 经
`POST /api/lots` 写入后同样读不到。

**修法**：`sync_positions_to_lots.py` 的 `LOT_ID_PREFIX` 由 `pos_` 改为 **`lot_pos_`**
（`lot_pos_603629_sh` = 18 字符，满足 `ID_RE` 与 `_MAX_ID_LEN = 40 - 2`）。
旧文件备份至 `data/.backup/lots-pos-prefix-20261027/`。

**连带**：改前缀后旧 `pos_*_p` 监控规则成为孤儿（规则数 4→2，新旧各一套重复）。
已备份至 `data/.backup/monitor-rules-orphan-20261027/` 并删除，重启后仅剩
`lot_pos_159558_sz_p` / `lot_pos_603629_sh_p` 两条。

**同类脚本缺陷**：`--help` 抛 `ValueError: unsupported format character '?' (0xff08)` ——
argparse 的 `help=` 走 %-格式化，字面 `%` 必须写 `%%`。已修。

### 27.2 新闻入扩展数据表 `news_feed`

**背景**：Miniflux RSS 抓取自 10-19 起已并入 TSP 调度
（`tb_news_seg_1400/1830` + `tb_news_input_0830/1840`），运行正常，产物是
`scripts/trading/news/raw/seg/YYYY-MM-DD_HHMM.json` 裸文件 —— **策略/监控/因子都读不到**。

**新增表**：`news_feed`（`mode=timeseries`，`time_field=published_at`）
字段 `date/published_at/category/feed_title/title/url/summary/hash`。
写入 **67,762 行**，48 个日分区，覆盖 2026-09-03 ~ 10-27，hash 全唯一。

**新增脚本**：`scripts/trading/scripts/import_news_to_ext.py`（幂等，`--dry-run` / `--days` / `--batch`）。

**踩坑（关键）**：首次导入 74,113 条只落 1,204 行（每天 1 行）。
根因是 `write_ext_parquet` 的去重键固定为 `symbol`：
```python
key: str | list[str] = "symbol" if "symbol" in df.columns else df.columns[0]
if tf and tf in df.columns:          # 只有配置了 pull.time_field 才会变成 [symbol, tf]
    key = [key, tf]
```
所有新闻的 `symbol` 都是占位值 `NEWS` → 整日被 `unique(keep="last")` 收敛成 1 行。
修法：给该表配置 `pull.time_field = published_at`（走
`PUT /api/ext-data/{id}/pull`，注意 `PUT /api/ext-data/{id}` 的 `UpdateExtReq` **不含 pull 字段**）。
坏分区已归档 `data/.backup/news_feed-bad-dedup-20261027/`。

### 27.3 能力评估：哪些"新功能改造"实际做不到

诚实记录，避免后续重复评估：

| 设想 | 结论 |
| --- | --- |
| ext-data timeseries 落新闻 | ✅ 已实现（本节） |
| 监控规则按新闻关键词推送 | ❌ **架构不支持**：`MonitorRuleEngine._match_conditions` 只读行情 enriched 帧的列（close/change_pct/signal_*），新闻在 `ext_data` 中不在该帧内。`monitor_ext_fields` 是**给已产出告警附标签**（概念/行业），不参与条件判断 |
| 新闻情绪 → market_level 表 | ⚠️ 可行但需情绪打分；AI 网关 `stream:false` 不可用，简单词典方案准确率有限 |
| 新闻因子进 definitions | ⚠️ 新闻行无 symbol（仅 URL/标题/摘要），需先做实体识别，工作量与准确率均不确定 |
| 新闻源配置进 config_backup | ❌ 18 个备份类别中无 ext_data 的 pull 配置；Miniflux URL/token 硬编码在 `miniflux_search.py` |

### 27.4 实时行情恢复

`realtime_quotes_enabled` 实测为 `False`，导致监控引擎整段不执行
（`quote_service` 的 `if stock_ready: engine.evaluate(...)` 不进入）。

**排查澄清**：`TickFlow mode=none` 但 `realtime_data_provider=fuyao`，
`realtime_mode()` 走插件分支返回 `full_market`，`is_realtime_allowed()=True` ——
**权限一直正常**，只是 preferences 里的开关是 False。

**已开启**（`PUT /api/settings/preferences/realtime-quotes`）：实测 21:49:47 启用，
轮询 6.0s，21:49:58 拉取 5579 股票 + 2085 ETF + 8 指数（10.4s），
21:50:19「收盘 最终行情同步完成，进入休盘态」。

**重要的设计澄清（不是 bug）**：监控评估只在连续竞价时段进行——
```python
morning   = 9:30 <= t <= 11:30
afternoon = 13:00 <= t <= 15:00
```
`_is_continuous_trading()` 注释明确「排除集合竞价、午间与 15:00 后收盘缓冲，
不对竞价/收盘后的陈旧价告警」。故 21:50 查 `/api/alerts` 为空**是正确行为**，
明日 9:30 起才会真正评估。

**规则命中已验证**（离线喂帧）：
```
[stock] 命中 lot_pos_603629_sh_p  利通电子  price=73.55
[etf]   命中 lot_pos_159558_sz_p  半导体设备ETF  price=0.751
```
注意两条规则 `asset_type` 不同（stock / etf），需**分别**喂不同资产类型的帧才会命中——
首次测试用全 stock 帧只命中 1 条，属设计使然。

### 27.5 回滚

```bash
git revert <本次 commit>
# lots 回退：恢复 data/.backup/lots-pos-prefix-20261027/ 的 pos_*.json
#           并把 sync_positions_to_lots.py 的 LOT_ID_PREFIX 改回 "pos_"
# 实时行情关闭：PUT /api/settings/preferences/realtime-quotes {"realtime_quotes_enabled": false}
# 删除新闻表：DELETE /api/ext-data/news_feed
```

---

## §28 新闻热度聚合：news_feed → news_count 扩展表（2026-10-27）

### 28.1 目标

`news_feed`（§27.2）是新闻原文，策略读不到「这只股票今天被提了多少次」。
本节把它聚合成 `(symbol, date, count)` 时序表，使策略/因子可直接引用。

### 28.2 匹配口径（关键决策）

用维表全称做**精确子串匹配**，宁可漏报不误报。三条约束：

| 约束 | 理由（实测依据） |
| --- | --- |
| **名称长度 ≥ 4** | 3 字名共 767 个，混着「机器人」「太阳能」这类通用词。实测「机器人」当日 66 条命中里几乎全指行业概念而非 300024.SZ，误报率极高 |
| **通用词黑名单** | 即使 ≥4 字，「东方财富」「中国平安」「建设银行」等既是公司名又是常用表达，单列禁用 |
| **重名标的不参与** | 维表有 16 个名称对应多个 symbol（如「百联股份」→ 600631/600827），无法判定指向，直接跳过而非猜测 |

最终可用名称 **7308 个**（维表 5889 股票 + 2253 ETF/LOF 中筛出）。

### 28.3 新增表与脚本

**表**：`news_count`（`mode=timeseries`，`time_field=date`）
字段 `symbol / date / count`。写入 **14,627 行**，48 个日分区，覆盖 2026-09-03 ~ 10-27。

**脚本**：`scripts/trading/scripts/build_news_count.py`（`--dry-run` / `--days` / `--batch`）。
**必须用 trading venv 跑**（系统 python 无 polars）：
```bash
scripts/trading/.venv/bin/python3 scripts/trading/scripts/build_news_count.py
```

**定时任务**：`tb_news_count` 工作日 **22:30**。必须排在各次 `news_collect_seg`
（08:25/14:00/18:30/22:21）之后，取当日最后一轮 seg 已落盘的时刻。
job 数 26 → **27**。

### 28.4 踩坑：`/rows` 的参数名是 `start_date`/`end_date`

首版脚本用 `?start=&end=`，接口**静默忽略**（无报错），只返回最新一天分区，
导致「48 天数据完全相同、每天都是 370 只同样标的」的假结果。

正确参数（`api/ext_data.py:587`）：
```
start_date / end_date   # 时序起止日期
date                    # 单日分区 (alias)
```
**教训**：ext-data rows 接口对未知 query 参数不报错，取值异常时先核对参数名。

### 28.5 验证

| 项 | 结果 |
| --- | --- |
| `GET /api/ext-data/news_feed/rows?start_date=...` | 1200 行（10-27） |
| `GET /api/ext-data/news_count/rows?...&sort=count:desc` | 370 行，top 002249.SZ ×12 |
| 自动带出 name | `{'symbol':'002249.SZ', ..., 'name':'大洋电机'}` |
| **因子列注册** | `ext_news_count_count`「个股新闻热度·提及次数」出现在 `/api/backtest/factor/columns`（78 列之一） |
| 定时任务 | `trading scripts jobs registered: 27` |

**因子列自动注册是本改造最大价值**：无需改策略引擎，`news_count` 即可作为
策略打分项或过滤条件直接引用（与 `ext_gn_ths`/`ext_hy_ths` 同一机制）。

### 28.6 持仓实测（数据稀疏）

| 标的 | 有新闻天数 | 近期 |
| --- | --- | --- |
| 603629.SH 利通电子 | 6 天 | 10-26 ×1、10-21 ×4 |
| 159558.SZ 半导体设备ETF | 3 天 | 最近 09-18 |

**结论**：ETF 几乎不出现在财经新闻里（新闻多为个股/板块视角），
`news_count` 对 ETF 持仓价值有限，对个股持仓才有意义。

### 28.7 回滚

```bash
git revert <本次 commit>
DELETE /api/ext-data/news_count     # 删表（数据在 data/ext_data/news_count/）
# 从 job 列表移除 ("tb_news_count", ...) 一行
```

## §29 升级上游 v0.3.19 → v0.3.24（2026-10-30 ~ 10-31，两轮合并）

### 29.1 背景

上游在 10-30 连发 v0.3.23、v0.3.24 两版。用户按既有流程要求「根据我们之前的
原则来升级和解决冲突」。两轮分别合到 tag，不追未发版 commit。

| 轮次 | tag | commit | 跨度 |
| --- | --- | --- | --- |
| 第一轮 | v0.3.23 | `02712af0` | 79 文件 / +3258−416 |
| 第二轮 | v0.3.24 | `c54efda2` | 128 文件 / +7809−1012 |

v0.3.23 时 `upstream/main` 还有 3 个未发版 commit（`b8f1ebaa` 挖掘锁 /
`e2c84dbe` 龙虎榜 null / `2d629197` 回测口径 + X_OK），当时一度面临
「只合 tag 还是 cherry-pick X_OK」的选择；v0.3.24 一次性把这 3 个都发了，
该选择题自动消失。

合并提交：`9cf0193d`（v0.3.23）、`6bc28008`（v0.3.24）。

### 29.2 v0.3.19 → v0.3.24 上游主要变化

| 簇 | 内容 |
| --- | --- |
| 数据完整性 | 日K自检、精准修补、数据版本管理、`/api/data/status` 忙时读旧缓存 |
| 性能 | DuckDB 读并发（cursor 独立连接 + 信号量）；DDL 收口 `repo.refresh_view`（持 `_ddl_lock`） |
| 扩展数据 | 序列粒度 `granularity`（auto/intraday/daily），`series` 端点支持 `days` |
| 回测 | 成交口径大修（移动止损峰值、跌停封板拦截、除权日涨停参考价、夏普 ddof=1）；`force` 强制重跑 |
| 资源 | 策略/信号/因子资源包导入导出（`/api/definitions/resources*`） |
| AI | Codex CLI 工具调用、401 识别加词边界、自定义可执行路径校验可执行位 |
| 桌面 | 单实例锁、跳过迁移时补捞 preferences/secrets |
| 修复 | 龙虎榜 thscode 为 null 崩溃、挖掘旧格式锁、Data 页 busy 降级不再整页崩 |

### 29.3 冲突处理（实测 3 个，非预估）

预估「两边都改过」的文件有 4 个（`Layout.tsx`/`api.ts`/`kline_sync.py`/
`daily_pipeline.py`），但 `Layout.tsx` 与 `api.ts` 上游均为**追加式**改动，
git 自动合并成功。真正冲突 3 个：

| 文件 | 冲突性质 | 解法 |
| --- | --- | --- |
| `.gitignore` | 两边各自追加忽略规则 | 两边都保留（LoopX/记忆/交易脚本 + 上游 `relicensing/`） |
| `backend/app/services/kline_sync.py` | 上游重构了我们的实现 | 见 29.4 |
| `backend/app/jobs/daily_pipeline.py` | ETF 起点计算两套语义 | 见 29.5 |

### 29.4 `kline_sync.py`：视图刷新收口与 ETF 分表

上游把运行期视图重建统一收口到 `repo.refresh_view(name, glob)`
（`backend/app/tickflow/repository.py`），持 `_ddl_lock` 修复并发
Catalog write-write conflict，且允许在 `finally` 中 `cursor.close()`。
但其调用点写法**写死** `"kline_minute"`。

二开必须按 `asset_type` 取表名（`_minute_table()`：股票 `kline_minute` /
ETF `kline_etf_minute`）。若照抄上游，ETF 分钟K会被刷进股票视图，读侧按
`asset_type="etf"` 查不到数据。

**解法：保留我们的表名选择，改用上游的 refresh_view。**

```python
d = repo.store.data_dir.as_posix()
view_name = _minute_table(asset_type)
repo.refresh_view(view_name, f"{d}/{view_name}/**/*.parquet")
```

连带影响：`backend/tests/test_minute_etf_routing.py`（二开自建测试，上游无此
文件）原本 mock `repo.db.execute` 捕获 SQL 字符串，改造后需捕获
`repo.refresh_view` 的 `(name, glob)` 实参。断言语义不变（表名按 asset_type、
glob 指向对应目录），另加一条「glob 必须含 `/kline_etf_minute/`」防止只对表名。

**排查提示**：全仓 `refresh_view(` 调用点有 9 处，其余 8 处（`kline_daily`、
`instruments`、`kline_enriched` 等）与 asset_type 无关，无需改造。

### 29.5 `daily_pipeline.py`：ETF 回补起点（C 方案）

ETF 日K 起点有三套语义：

| 场景 | 上游 v0.3.24 | 二开（源自 `5bca7768`，基线 v0.3.8） |
| --- | --- | --- |
| 有 `override_start_date` | 用 override | 用 override |
| 无 override，enriched 有日期 | `etf_dates[-1]`（最新） | `min(最早 daily, 最新 enriched, today−365)` |
| 无 override，enriched 空 | `today − 365` | `today − 365*3` |

上游新测试 `test_etf_repair_fills_missing_days_before_latest_enriched[False-False]`
断言「修复场景下从最早坏日（`etf_stale_day`）开始」，实测二开逻辑下拿到
2025-10-30 而非 2026-10-28 —— 因为二开把起点拉到一年前（更早），
后续 `if etf_start > etf_stale_day: etf_start = etf_stale_day` 的前移条件
永不成立。

**后果**：每次 ETF 数据修正都从一年前盲扫 2253 只 ETF，而实际只坏了 1~2 天。

**C 方案（用户明确选择）**：`etf_stale_day` 优先于二开回补分支。

```python
if override_start_date is not None:
    etf_start = override_start_date
elif etf_stale_day is not None:      # 新增：已知坏分区，精准修
    etf_start = etf_stale_day
elif etf_dates:
    ...二开原有回补逻辑...
else:
    etf_start = today - _td(days=365 * 3)
```

选择理由：上游测试的诉求是「修复场景要从最早坏日开始」，二开逻辑的价值在
「日常场景防止数据覆盖不足」。C 兼顾两者，改动 3 行，且避免每次升级都撞同一
个冲突（B 方案改测试会留下永久技术债；A 方案删回补会丢掉「LOF/ETF 日K 漏补」
的既有保护）。

### 29.6 守卫与契约同步

| 守卫 | 变更 | 理由 |
| --- | --- | --- |
| `backend/tests/test_layering_no_service_to_api.py` | `ALLOWLIST` 增 `("app/services/quote_service.py", "app.api.regime")` | 上游 v0.3.24 数据完整性修正后同时失效 regime 缓存，与既有 `api.overview` 同模式，属官方架构非我们引入。棘轮语义是「只禁新增」，故需登记 |
| `backend/tests/test_openapi_contract.py` | 增 `GET /api/definitions/resources` | 被既有 `("GET", "/api/definitions", "read:analysis")` 前缀规则连带放开，属只读资源目录，与目录读面同级 |

**开放面安全性实测**（`required_scope()` 实跑，不只看规则表）：

| 端点 | scope |
| --- | --- |
| `GET /api/definitions/resources` | `read:analysis`（连带放开） |
| `POST /api/definitions/resources` | `None` → 403 |
| `POST /api/definitions/resources/export` | `None` → 403 |
| `POST /api/definitions/resources/export/preview` | `None` → 403 |
| `POST /api/definitions/resources/inspect` | `None` → 403 |

**写面未扩大**：resources 的写端点全是 POST，不在规则表内。

### 29.7 测试修复（均先验证在纯上游 tag 复现，非本合并引入）

| 文件 | 问题 | 处理 |
| --- | --- | --- |
| `test_minute_etf_routing.py` | **二开自建测试**，mock 旧实现 `db.execute` | 改捕 `refresh_view` 实参 → 7 passed |
| `test_kline_sync_failed_out.py` | 上游新增测试未隔离宿主 `daily_data_provider=fuyao`，走自定义源分支绕开 mock | 加 `monkeypatch.setattr(kline_sync.preferences, "get_daily_data_provider", lambda: "tickflow")` → 2 passed |
| `test_ai_provider.py` | 宿主 `/usr/local/bin/codex` 真实存在抢先命中；v0.3.23 实现只查 `is_file()` 未校验 `X_OK` | 加 `_MACOS_CODEX_BIN_DIRS` mock（v0.3.24 已含 X_OK 修复）→ 58 passed |

**已知偶发（非本次引入）**：`test_screener_run_all_progressive.py::test_run_all_second_run_orders_by_recorded_timings`
连跑 3 次 2 红 1 绿，纯上游 v0.3.24 同文件 8 passed。依赖执行时序，属既有 flaky。

### 29.8 从 NAS 迁移来的无记录逻辑

`daily_pipeline.py` 的 ETF 回补逻辑（覆盖不足 1 年回补、首次空回补 3 年）
来自 `5bca7768`（2026-10 迁移，基线 v0.3.8），**changelog 此前无任何记录**，
意图靠代码注释推断。本次通过 C 方案明确了它与上游 `etf_stale_day` 的优先级，
后续若再遇冲突可参照 29.5。

### 29.9 验证结果

| 项 | 结果 |
| --- | --- |
| 后端全量测试 | **3831 passed / 8 skipped / 1 xfailed**（185s） |
| 前端 `tsc --noEmit` | 0 错 |
| 前端 `pnpm build` | ✓ 14.12s |
| 版本三处一致 | `VERSION` / `backend/pyproject.toml` / `backend/app/__init__.py` = 0.3.24 |
| 服务重启 | 20s 起，`/health` version 0.3.24，**0 ERROR** |
| 启动日志 | `trading scripts jobs registered: 27`、`monitor engine loaded: 2 rules`、`paper watch synced at startup: 0 strategies` |
| 页面 | `/` `/trades` `/settings` `/backtest` `/s10` 全 200 |
| 二开端点 | `/api/lots`、`/api/definitions`、`/api/trades/health` 均 200 |

### 29.10 操作踩坑

1. **`git merge --abort` 会失败**：若 merge 期间手改过测试文件，abort 报
   `Entry '<file>' not uptodate. Cannot merge.` +
   `fatal: Could not reset index file to revision 'HEAD'.`，merge 状态卡住。
   **绕行：`git add -A` 后直接 `git commit` 完成该次 merge，不要再试 abort。**
   动手前先把待保文件 `cp` 到 `/tmp/keep_*`。
2. **探活必须用 `/health` 不是 `/api/health`**：后者被 SPA 兜底返回 HTML。
3. **每次 `uv run`（含跑 pytest）都会重写 `backend/uv.lock`**，把 `revision`
   5→3 并把 version 拉到当前版本，提交前须 `git checkout -- backend/uv.lock`。
4. **判断「是不是我们引入的失败」必须先导出纯上游跑一遍**：
   `git archive <tag> | tar x -C /tmp/wt && cd /tmp/wt/backend && uv run pytest ...`
   本次 3 个测试修复全靠这一步定性。

### 29.11 独立故障：LGDB 直连挂掉（非升级引起）

升级完成后 `/api/s10/premium` 卡死 60s+，日志连续
`S10 动量: LGDB 日k <code> 读取失败 (3 次): timed out`。

**诊断**：LGDB 直连 `10.10.10.15:7899` 超时（`HTTP 000`），桥
`10.10.10.10:3021/health` 正常 200。进一步：
`ping 10.10.10.15` 100% 丢包，但 **SSH（`ssh win10ltsc`）与 RDP 3389 可用**，
445/7899/17709 超时 —— 主机活着，是服务进程不在。

**根因**：Windows 侧 `tasklist | findstr stockdb` 无输出，`schtasks /query
/tn stockdb-service` 任务存在但未运行。

**恢复**：

```bash
ssh win10ltsc "schtasks /run /tn stockdb-service"
# 约 30s 后 curl http://10.10.10.15:7899/?cmd=len&t=日k&json=1 → 200
```

恢复后 `tasklist` 见 `stockdb.exe`，`len = 19,981,771`，
`/api/s10/premium` 从 60s 超时变为 **0.78s 返回 200**。

**排查要点**：ping 不通不代表主机挂了（Windows 默认禁 ICMP），
先试 3389/22 判断主机存活，再查服务进程。

### 29.12 回滚

```bash
git revert -m 1 6bc28008   # 撤销 v0.3.24
git revert -m 1 9cf0193d   # 撤销 v0.3.23
```

备份：`/tmp/tsp-pre-upgrade-v0.3.23-20261030-183348.tar.gz`（300M）。

---

## §30 升级上游 v0.3.28 → v0.3.29（2026-11-04）

### 30.1 背景

上游发布 v0.3.29（`6dd37058`）。用户要求先判断「升级冲突吗，不冲突就升级」。

| 项 | 值 |
| --- | --- |
| 起点 | v0.3.28（工作区 `058d969c`） |
| 终点 | v0.3.29（`6dd37058`） |
| 跨度 | 17 文件 / +294−39 |
| 合并提交 | `a6d4c5e0` |
| 备份 | `/tmp/tsp-pre-upgrade-v0.3.29-20261104-160122.tar.gz`（305M） |

`v0.3.29..upstream/main` 无未发版 commit，v0.3.29 即当前上游 HEAD。

### 30.2 上游主要变化：Windows 桌面客户端白屏

| 文件 | 作用 |
| --- | --- |
| `backend/app/frontend_static.py`（新增） | `FrontendStaticFiles` / `frontend_file_response`，前端资源固定 MIME（.js→`text/javascript` 等 9 种），绕开 Windows 注册表文件关联把 .js 当 .txt 返回导致白屏 |
| `backend/app/startup_diagnostics.py`（新增） | `startup_phase(logger, name)` 上下文管理器，输出 `startup phase start/end: <name> (N.NNNs)` |
| `backend/app/main.py` | 启动流程逐段包 `startup_phase`（auth bootstrap / data store / repository / signal seeding / factor import / mining manager / guardian / enriched 等） |
| `backend/app/tickflow/repository.py` | `DataStore.__init__` 的 legacy 迁移、DuckDB 连接、视图注册、`_register_unified_views` 全部包计时；`refresh_view` docstring 措辞修正 |
| `packaging/` | `TSP.exe.config`（新增）、`tsp.iss` |
| 测试 | `test_desktop_startup.py` +38、`test_packaging_spec.py` +25、`test_spa_static_routes.py` +82 |

`VERSION` / `backend/pyproject.toml` / `frontend/package.json` / `backend/app/__init__.py`
（`_FALLBACK_VERSION`）四处版本号同步为 0.3.29。

### 30.3 冲突处理：0 个

本次升级**无任何真实冲突**，是 v0.3.19 以来最干净的一次。逐个核实：

| 文件 | 判定 |
| --- | --- |
| `backend/app/tickflow/repository.py` | **两边都改但不相交**：上游改 40/153/187/313/523 行（全是包 `startup_phase`），我们二开改 722~2182 行（分钟表路由、批量读写等），git 自动合并无冲突 |
| `backend/app/main.py` | 上游把启动各段包进 `startup_phase()`；我们新增的 `s10_premium`/`moneyflow`/`trades` 三个 router 与 httpx 日志降噪段保留在原地（合并后实测在 53-55 行 import、688-690 行 `include_router`） |
| `VERSION` / `desktop.py` | `git diff v0.3.28 HEAD` 显示只有 `old mode 100644 → new mode 100755` 的权限位差异，内容我们没改过，与上游内容变更不冲突 |
| `__init__.py` / `pyproject.toml` / `package.json` | 纯版本号，同上 |

**注意**：`git log --name-only v0.3.28..HEAD` 会列出上百个文件（含全部二开文件），
因为本地 `main-custom` 领先 tag 数十个 commit。判断「两边都改」必须用
**`git diff v0.3.28 HEAD -- <file>` 是否为空**，不能用 `git log --name-only` 的交集。

### 30.4 验证

| 项 | 结果 |
| --- | --- |
| 后端全量 | **4445 passed / 8 skipped / 1 xfailed**（318s） |
| 唯一失败 | `test_screener_run_all_progressive.py::test_run_all_second_run_orders_by_recorded_timings`，连跑 3 次 2 红 1 绿，v0.3.24 升级时已定性为**既有偶发**，非本次引入 |
| `tsc --noEmit` | 0 错 |
| `pnpm build` | ✓ 14.20s（echarts chunk 1035kB 超限属既存警告） |
| 重启 | `launchctl kickstart -k` → 20s 起，`/health` version **0.3.29** |
| 启动日志 | 0 ERROR；`trading scripts jobs registered: 28`；上游新的分段计时全部正常输出 |
| 页面 | `/` `/trades` `/settings` `/backtest` `/s10` `/news` 全 200 |
| API（带 cookie） | `/api/lots` `/api/definitions` `/api/trades/health` `/api/regime/state` `/api/s10/premium` 全 200 |

### 30.5 操作踩坑

- **`git commit` 报 `Unable to create '.git/index.lock': File exists`**：本次第一次 commit
  失败，但检查时锁文件已经消失且 merge 已生成 `a6d4c5e0`。与 v0.3.23 那次 `index.lock`
  假错同源——**先 `git log` 确认是否已提交，再决定要不要删锁**，不要一见到 lock 就删。
- **`git merge --abort` 不可用**（沿用 §29 结论）：merge 状态卡住时 `git add -A` 后直接
  commit，不要试 abort。
- 升级前 `stash push -u` 会把未提交改动（`briefing_materials.sh` 修改 + 未跟踪的
  `premarket_facts.py`）一起收起，merge+commit 后 `stash pop` 恢复，本次无丢失。

### 30.6 回滚

```bash
git revert -m 1 a6d4c5e0
```

## §31 ext 回补「当日标的清单」四级兜底：修 `kline_daily_ext` 每日空转（2026-11-04）

### 31.1 现象

`data/kline_daily_ext/` 与 `data/kline_etf_daily_ext/` 的末分区停在 `date=2026-10-30`，
**2026-11-03 与 2026-11-04 两个交易日全空**。每日日志形态固定：

```
ext 回补: 1 天, 股票 5992 只 / ETF 2202 只
[WARNING] ext 回补 2026-11-04: 索引中无该日期键 (ymd=20261104), 可能索引过期 —— 本日 0 只可补, 未写入任何分区
ext 回补完成: 0 行, 失败 0, 写入 {'stock': 0, 'etf': 0}
```

注意第一行「股票 5992 只 / ETF 2202 只」是**全市场只数**，不是本日实际要补的只数 ——
读日志时极易误判成「任务正常跑了」。

### 31.2 先排除的两个可能

| 可能 | 实测 | 结论 |
| :--- | :--- | :--- |
| 数据源没有 | `curl "http://10.10.10.10:7899/?cmd=len&t=日k:600519:20261104&json=1"` → `1`；11-03 同 | **不是**，LGDB 有数 |
| 任务没执行 | 11-03 试 4 次、11-04 试 8 次，日志齐全 | **不是**，任务在跑 |

> 探 LGDB 必须用 `backend/app/services/lgdb_endpoint.py` 里的真源 `10.10.10.10:7899`，
> **不是 `10.10.10.15:7899`**（.15 已停服，curl 返 000）。

### 31.3 根因

```
索引缓存的 mtime 判据允许最多 1 天旧 (DEFAULT_MAX_AGE_DAYS = 1)
  → 每晚 23:00 那次重试重建索引时，LGDB 只有到「昨天」的日K
  → 重建出的索引必然缺「今天」
  → 次日 19:00 主管道复用一个仅差 1 天、判为「未过期」的缓存
  → symbols_for_day() 返回 []
  → 每天 0 只空转
```

内容侧证据：`data/.cache/lgdb_daily_index.json` 最新日期键 = `20261103`（6501 天），
而 LGDB 侧 `20261104` 有 7608 条键。**索引永远落后一天，正好卡在 mtime 判据的容忍边界上。**

### 31.4 放大器：管道重试把 1 次空转放大成 12 次

`core_ready` 判据是「enriched 分区行数 ≥ 全市场 90%」（`ENRICHED_COVERAGE_MIN = 0.90`）。
11-03 / 11-04 都判不成就绪，于是 `daily_pipeline_retry`
（`CronTrigger(day_of_week="mon-fri", hour="20-23,0-7", minute=0)`）每小时重试整个管道，
**每次重试都再调一次 Step 2.4**。问题被放大 12 倍，但根因不变。

### 31.5 关键数据：为什么必须取并集，不能只信本地

| 日期 | 本地日K（股+ETF） | LGDB 索引当日 | 本地独有 | **索引独有** |
| :--- | ---: | ---: | ---: | ---: |
| 2026-10-30 | 7744 | 7594 | 152 | **2** |
| 2026-11-03 | 7745 | 7592 | 155 | **2** |

- 本地独有 155 只抽样探测（`158030` / `158036` / `001381`）**LGDB 全返 0** → 本地有而 LGDB 无，按本地清单拉是白跑。
- **索引独有 2 只 `002731` / `164902`：LGDB 有（`cmd=len` 返 1），本地日K没有。只信本地清单会永久漏掉这两只。**

→ 结论：**清单必须是并集**。

另外本地当日分区的完整性本身没问题：`kline_daily` 10-30=5570 / 11-03=5569 / 11-04=5571 行；
`kline_etf_daily` 10-30=2174 / 11-03=2176 / 11-04=2188 行。因为
`repository._write_daily_partition` 是 **merge-upsert**（按 `(symbol,date)` 合并、原子替换），
当日分区盘中就被实时行情逐步撑满，19:00 主管道再 upsert 一次即收盘完整版。

### 31.6 改法：`symbols_for_day_plus()` 四级兜底

| 级 | 条件 | 动作 | 日志 |
| :--- | :--- | :--- | :--- |
| ① | 索引当日有键 | 直接用（与原行为一致） | — |
| ② | 索引缺 + 本地当日日K有 | 取 **并集** | `索引 N 只 + 本地 M 只 → 并集 K 只` |
| ③ | 索引缺 + 本地也没有 | **单键探测** LGDB（`日k:<600519>:<ymd>`，实测 **22ms**） | 见下 |
| ④ | 全部落空 | 返回 `[]`，由调用方告警 | `可用标的清单为空` |

③ 的三档结果（**不可合并成一档**）：

| 探测结果 | 语义 | 动作 |
| :--- | :--- | :--- |
| `present` | LGDB 确实有这天 | **重建全表索引**（`max_age_days=0` 绕过 mtime 判据）拿完整清单 |
| `absent` | 标杆代码（600519）今天也没有 | 当日确实未入库 → 本轮不写，留待下一轮，只 INFO |
| `unreachable` | 标杆代码连历史日K都取不到 | LGDB 链路异常 → **WARNING** |

> ⚠️ `present` 时**绝不能只补探测的那一只** —— 单只补进去会写出一个只有 1 行的残缺分区，
> 比不写更糟。

### 31.7 逐日缺口感官（原判据会吞掉部分缺失）

原判据是**汇总级**的 `total_rows == 0`：只要别的天补成功，`total_rows > 0`，
「某天缺 2 只」就永远不会告警。改为**逐日粒度**：应补 N 只、实得 M 行，
不足 90% 即 WARNING，并由 `backfill_dates()` 回传 `thin_days`。

### 31.8 改动清单

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/lgdb_date_index.py` | 新增 `probe_day()` 三态单键探测、`_len_of()`、常量 `PROBE_CALIBRATION_CODE="600519"` / `PROBE_TIMEOUT=10.0` |
| `backend/app/services/lgdb_daily_ext_backfill.py` | 新增 `_local_codes_for_day()` / `symbols_for_day_plus()`；`_process_day` 改用新清单；`backfill_dates()` 加逐日缺口告警与 `thin_days` 返回；CLI `main()` 同步 |
| `backend/app/services/lgdb_ext_backfill_mp.py` | `worker()` 改用 `symbols_for_day_plus()`，避免历史大回补重演静默跳过 |
| `backend/tests/test_ext_backfill_day_resolution.py` | 新增 10 个用例 |

**未改** `load_date_index` 的 mtime 判据本身 —— 那是 2026-11-01 刚定的共享语义
（ext / ohlcv / quality_audit 三处共用），本修法只把「当日清单」这一层从「信索引」
改为「索引 ∪ 本地 ∪ 探测」，不动共享口径。

### 31.9 验证结果

| 项 | 结果 |
| :--- | :--- |
| 新增测试 | 10 passed |
| 后端全量 | **4455 passed / 8 skipped / 1 xfailed**（330.55s） |
| 唯一失败 | `test_screener_run_all_progressive.py::test_run_all_second_run_orders_by_recorded_timings` —— **既有 flaky**（连跑 3 次 2 红 1 绿，纯上游同样偶发） |
| 真跑回补 11-03 + 11-04 | **15200 行，失败 0，thin_days []** |

分区验收：

| 分区 | 行数 | pe_ttm 非空 | pb 非空 | total_mv 非空 |
| :--- | ---: | ---: | ---: | ---: |
| `kline_daily_ext` 2026-10-30 | 5614 | 5522 | 5614 | 5614 |
| `kline_daily_ext` 2026-11-03 | 5617 | 5520 | 5617 | 5617 |
| `kline_daily_ext` 2026-11-04 | 5621 | 5522 | 5621 | 5621 |
| `kline_etf_daily_ext` 2026-10-30 | 1980 | 0 | 1980 | 1980 |
| `kline_etf_daily_ext` 2026-11-03 | 1975 | 0 | 1975 | 1975 |
| `kline_etf_daily_ext` 2026-11-04 | 1987 | 0 | 1987 | 1987 |

> ETF 表 `pe_ttm` 全空属正常：LGDB 的 ETF 记录不带 TTM 市盈率。

抽查 `600519.SH` 2026-11-04：`pre_close 1480.0` / `pct_chg -2.27` / `pb 6.67` /
`total_mv 1.808e12` / `volume_hand 65434`，口径正常。

### 31.10 代价

- 索引缺当日键时多打 1~2 次 22ms 探测，可忽略。
- 并集比纯索引多试约 150 只 LGDB 没有的标的（各返 0 行），换来不漏 LGDB 独有的标的。
  **只在索引缺当日键时才会走到这条分支**，索引正常时行为与改动前完全一致。
- `present` 时的一次全表重建约 22s / 460MB JSON —— 只在「索引缺键且本地也空」时才触发，
  正常交易日不会发生。

### 31.11 操作踩坑

1. **`timeout` 命令在 macOS 上不存在**（那是 GNU coreutils）。要限时用
   `gtimeout`（`brew install coreutils`）或直接给 bash 工具传 `timeoutMs`。
2. **写 fake client 时 `cmd=len` 绝不能做前缀归并**。第一版测试替身用「最长前缀命中」，
   导致 `日k:600519` 把 `日k:600519:20261104` 的 1 也算进去，
   `present` 与 `absent` 分不开、测试假绿。必须精确匹配。
3. **测 `symbols_for_day_plus` 的探测分支必须 mock `load_date_index`**，否则会真去
   请求生产 LGDB 并读真实的 `data/.cache/lgdb_daily_index.json`（460MB）。

### 31.12 回滚

```bash
git revert bb8f9f95
```

数据侧无需回滚（回补是幂等 merge-upsert）。

## §32 早报区块0：盘前事实接入早报素材（2026-11-04）

### 32.1 早报区块0：`scripts/ops/premarket_facts.py`

`briefing_materials.sh` 原本只有三个区块（昨日复盘 / 增量新闻 / 昨日新闻分析头部），
盘前要看的**隔夜外盘、连板股、风险类公告、停复牌、新股**全靠 08:30 的 agent
现取，取不到就没写。本次把这块前移成确定性脚本，产出固定为「区块0」。

取舍照抄 vibe-stock `orchestrator/src/finance/shortline/premarket.ts`：**只列客观事实，
不做好坏判断、不排序打分、不给参与倾向**。风险类只按标题命中 `RISK_WORDS` 归类置顶，
不代表利空。缺数据一律如实写「没取到」，不静默留白。

数据源三路，各自 fail-open（任一路挂掉只是少一段，不阻断早报）：

| 段落 | 来源 | 取法 |
| :--- | :--- | :--- |
| 隔夜外盘 | 腾讯 gtimg | `usDJI`/`usIXIC`/`usINX`（**后缀区分大小写**，`usdji` 返空壳不报错）+ 美元兑人民币 |
| A50 期指 | 新浪期指 | 单独一路，时间戳就近取 |
| 连板股 / 风险公告 / 停复牌 / 新股 | eltdx（通达信） | `f10.announcements` / `helpers.latest_suspended` / `helpers.ipo_calendar`；停牌另有一路本地日K口径 `_suspended_by_gap` 兜底 |

改法上唯一值得注意的是**停牌两路口径并存**：eltdx 给的是交易所口径名单，本地日K
口径给的是「上一交易日有行情、今日无行情」并附连续无行情天数（板一天 vs 板十天的
盘前含义不同）。本地口径缺今日分区时返回 `None` 表示「无法确认」，与「确认没有」
严格区分，不合并成一句。

`briefing_materials.sh` 侧改动只有三处：`FACTS_PY` 变量、失败时降级成一行说明、
把 `$FACTS` 插到输出块最前。**没有 `set -e`**，所以脚本异常不会带挂整个早报。

### 32.2 验证

- `scripts/ops/premarket_facts.py`：`ruff check` 全绿（新增文件按 CONTRIBUTING 要求零告警，
  修掉了 UP009/B905/RUF100/SIM105 四处）；`py_compile` 通过；实跑输出十段齐全，
  隔夜外盘四值 + A50 全部取到，无「没取到」占位。
- `briefing_materials.sh` 端到端实跑 `rc=0`，产出 232 行、区块 0/1/2/3 全在，
  区块0 头部为「## 区块0：盘前事实（… · 2026-11-04）」。
- `git diff --check` 无输出。

### 32.3 兼容性与回滚

- 区块0 是**纯增量输出**：早报下游按 `## 区块N` 标题定位，新增区块 0 不打乱既有解析。
  脚本缺失时产出「(盘前事实脚本缺失: …)」一行，不改变文件结构。
- 回滚：`git revert` 本提交。


## §33 日志轮转阈值调整：100MB/2000 行 → 512MB/20000 行（2026-11-04）

`scripts/ops/rotate_logs.sh` 原默认 `MAX_MB=100` / `TAIL_LINES=2000`。实测问题：
11-01 那次轮转前 `tsp-stderr.log` 已到 783MB，只留尾部 2000 行意味着清理掉的是
**几个小时的排障记录**——11-03 排查「新闻少跑两轮」时，相关行已被轮转吃掉。
按最坏 100MB/天估算，512MB 够 5 天，仍远低于磁盘水位（KEEP=7 份不动）。

改的是两个环境变量默认值，不动 copytruncate 执行顺序（先 `tail | gzip` 归档、
再 `truncate -s 0` 就地清空）。`docs/ops-log-rotation.md` 同步更新了默认值表、
第二节标题与两处示例回显。

### 33.1 验证

- `rotate_logs.sh`：`bash -n` 通过；`DRY_RUN=1` 回显「阈值=512MB, 保留=7份」，
  两个文件均「跳过(未超 512MB)」、`rc=0`。
- `docs/ops-log-rotation.md` 默认值表、第二节标题与两处示例回显已同步。

### 33.2 兼容性与回滚

- 只改两个环境变量的默认值，仍可用 `MAX_MB=… TAIL_LINES=…` 覆盖，历史归档不受影响，
  copytruncate 执行顺序未动。
- 回滚：`git revert` 本提交。

## §34 Schema 契约与数据健康快照（2026-11-06）

### 34.1 新写入 schema 真源

新增 `backend/app/services/schema_registry.py`，登记核心 Parquet 表的列名、类型、顺序、
主键和写入语义。仓库的日K merge、实时 merge、实时 enriched 覆写和精确修补在落盘前
统一调用 `normalize_frame()`：

- 缺列补 null、已有列按契约 cast、契约列按规范顺序排列；
- 默认保留 `repair_source` 等审计额外列，避免修复标记被静默丢掉；
- 历史分区**不重写**，读侧继续走 `scan_parquet_compat` / `scan_daily_parquet`；
- merge-upsert 时 `source` / `quote_ts` 为 null 不再抹掉同键已有值。

### 34.2 只读审计与健康快照

- `scripts/ops/schema_audit.py`：只读扫描 schema 变体、缺列、多列、列序/类型差异；
  默认不因历史漂移失败，`--fail-on-drift` 才按最近 N 个文件返回非零。
- `backend/app/services/data_health.py`：输出覆盖、新鲜度、schema、跨表 symbol 差集；
  维表分母排除名称含“退市”/“认购款”的明确非交易行，并把排除数量单独暴露。
- `GET /api/data/status` 新增 `coverage_ratio`、`schema_ok`、`consistency_ok`、`status`
  和完整 `health` 对象；`health` loader 使用独立 60s TTL，不在请求线程做重扫描。
- `docs/known-gaps.yaml` 登记已确认、暂不自动修复的缺口，避免与新事故混淆。

### 34.3 验证

- `uv run ... pytest tests -q`：**4647 passed, 8 skipped, 1 xfailed**。
- 新增/修改的 schema、health、repository、status 相关测试：144 passed。
- 新增文件 `ruff check` / `ruff format --check` 通过；`git diff --check` 无输出。
- 未重写任何历史 Parquet；审计脚本和健康快照均为只读。

## §35 P1 口径闭环：指数分母 / 维表状态 / 涨跌停价 / ETF 复权 / ref_close（2026-11-06）

### 35.1 指数分母与维表状态落库

- `instrument_status.apply_instrument_status()` 统一了股票/ETF/指数的状态派生，
  并接入 `sync_instruments()`、`sync_index_instruments()`、`sync_etf_instruments()`
  的写盘前链路；手工入口仍是 `scripts/ops/derive_instrument_status.py`。
- 指数用**最新分区**判定源覆盖：`.BJ` + fuyao → `provider_unsupported`，
  最新分区未出现 → `no_recent_data`。25 日并集会永久掩盖 2026-11-04 后的
  31 只固定缺口，因此不用于指数。
- 落库结果：股票 tradable 5726、ETF 2251、指数 568；健康快照指数 `568/568 green`。

### 35.2 权威涨跌停价

- eltdx 网关新增 `/price-limits`，回填脚本 `scripts/ops/backfill_price_limits.py`
  分批读取 `DailyPriceLimit` 并写入 `instruments.limit_up/limit_down`。
- `instrument_sync._preserve_limit_prices()` 只保留同日 `as_of` 的权威价；
  跨日不继承，避免昨天的涨跌停价被当成今天。
- 端口澄清：网关在 **8775**（`eltdx_gateway.sh` 写死 `--port 8775`）；8765 是
  Hermes sidecar，不是 eltdx。
- 已重启网关（`com.tickflow.tsp.eltdx`）并全量落库：请求 5726 只、解析 5577 只
  （97.4%）、失败批次 0；`001381.SZ`（IPO 前 5 日）写哨兵 `10000.0`。
  最终 tradable 5726 = 真实价 5576 + 哨兵 1 + `missing_pre_close` 149（老退市标的）。
- 新增护栏：单次请求 ≤200 只，省略 `codes` 直接 400 —— 否则全市场单请求会
  把网关共享锁占住数分钟，连带阻塞 `/limit-board`、`/market-mood`。

### 35.3 ETF 复权复核

- `classify_review()` 把 17 行 3x/4x/5x 整数倍跳变判为份额折算并清空复核清单；
  非整数倍异常仍留人工复核。2026-07-01 前无 ext 的覆盖瓶颈不变。

### 35.4 `ref_close` 列

- `kline_daily_ext` / `kline_etf_daily_ext` 契约新增 `ref_close`；股票由
  `close/(1+pct_chg/100)` 计算，ETF 用 `pre_close`。
- `price_limits.add_ref_close()` 提供读侧兜底；`scripts/ops/backfill_ext_ref_close.py`
  已回补最近 5 个分区（10-29..11-05），历史全量不迁移。
- 实测 `|close/ref_close-1-pct_chg|` 最大 `2.5e-14 pp`。

### 35.5 验证

- 定向与相邻模块回归：`154 passed`；D5 落库后网关/回填/涨跌停三文件
  `61 passed`。
- 后端全量：**4684 passed, 8 skipped, 1 xfailed**（220.47s）。
- 新增 `test_lgdb_daily_ext_ref_close.py`、`test_backfill_price_limits.py`、
  `test_eltdx_gateway_contract.py` 的 `codes` 护栏用例，并扩展状态/同步/复权测试；
  本轮改动文件 Ruff 无新增告警（两文件 7 条历史告警与 HEAD 版本一致）。
- `git diff --check` 无输出。

### 35.6 健康检查接入 H1~H4（N1-3）

- `scripts/trading/scripts/system_health_check.py` 的 parquet 探针新增
  `schema_contract()`，一次性产出 H1~H4 事实，内部复用
  `schema_audit.audit_tables()` 与 `data_health.health_snapshot()`。
- 口径：H1 registry 缺表=红；H2 最近 5 分区缺列=红（列序漂移=告警）；
  H3 最新分区少列=红；H4 `daily↔enriched` 不一致或日K出现维表外品种=红，
  `daily↔ext` 源缺口=告警。
- 自测补了 4 条坏输入（缺表 / 缺列 / 丢列 / 边界不一致），`--self-test` 34/34。
- 实跑：`28/29 通过`，唯一失败为既有 F2（近 24h 日志 ERROR 计数）。
- N1-1 结论同步确认：`_write_daily_partition()` 等 5 处写入口都走 `normalize_frame()`，
  `kline_etf_daily/date=2026-11-06` 列序已符合契约 → 新分区自愈，历史漂移不迁移。

### 35.7 eltdx 原始 summary 留档 + 盘后补跑签名修复 + 财务同步移出主进程（2026-11-06）

- **M11 原始 summary 留档**：`scripts/ops/eltdx_gateway.py` 新增
  `snapshot_raw()`，`/limit-board` 与 `/market-mood` 每次取数都把上游
  `N002~N014` 原值追加到 `data/eltdx_raw/<kind>/<date>.jsonl`，带
  `fetched_at`（`+08:00`）与派生行。同一天多次调用**追加不覆盖** ——
  11-05 实测同日两次 `N010/N012/N014` 分别是 34/16/34 与 17/8/17，
  只留最后一份就无法判断哪次对。目录可用 `TSP_ELTDX_RAW_DIR` 覆盖；
  写失败只告警，不影响取数。
- **网关端口默认值**：`--port` 默认从 8765 改为 **8775**（8765 是 Hermes
  sidecar，也会回 `/health`，手工起网关时极易查错进程）。
- **P0 盘后补跑修复**：`_pipeline_with_state()` 的 `_inner()` 原本不收参数，
  而 `_pipeline_retry` 会传目标交易日 → 2026-11-06 00:00~07:00 八次补跑
  全部 `TypeError`（整晚没有兜底）。改为模块级函数，`_inner(day_override=None)`
  同时支持「APScheduler 无参调用」与「补跑传日期」；新增
  `test_pipeline_job_accepts_optional_day_override` 锁住两种形态。
- **财务全量同步移出主进程**：同步此前跑在主服务线程里，重启即丢进度，
  且 income 表在 17:25 后 30 分钟无日志（上游请求疑似无超时）。改为
  launchd 一次性 job（`/tmp/com.tickflow.finsync.plist` 引导，表级
  `subprocess.run(timeout=3600)`），每张表独立子进程，卡住只砍该表。
  `data/financials/` 的落盘语义不变（单表完成后整表写 `part.parquet`）。
- **N0-6 落地后暴露的两个断路点（同一条链，均已修）**：
  1. `daily_health._read()` 的 `kind` 白名单没跟上新种类 → 状态文件里一出现
     `symbol_regression` 就整份判「无法读取」，boot 修补抛
     `DailyIntegrityError`。改为只校验「非空字符串」，结构校验（布尔/日期/枚举
     资产类型）保留；新增 `test_daily_health_state.py` 锁定。
  2. `integrity_check.KIND_LABELS[i.kind]` 对未知 kind 直接 `KeyError`。
     补 `symbol_regression` 标签并改成 `.get(kind, kind)` 降级；
     `test_report_renders_symbol_regression_and_unknown_kinds` 锁定。
  3. **少品种把整个资产锁死**：`symbol_regression` 以 `needs_raw=True` 进入
     `daily_health` 后，`assert_usable` 把它当 blocking。指数 11-04 少 31 只
     （`provider_unsupported`）→ 股票/ETF 的 `assert_usable` 直接抛错，
     回测、选股、enriched 缓存全部停摆（实测 `stock/etf/index` 三族全 BLOCKED）。
     改为 `assert_usable` 跳过 `symbol_regression`：仍保留在状态里供报告与
     修补重试，但不阻断其它品种计算；`snapshot/missing/corrupt` 照旧阻断。
  结论：**「检测到了」不等于「能修」**，N0-6 的验收必须跑到 `run_repair` 真正
  开始拉数，而不是只看到 9 issues；同时要验证修不回来的源缺口不会把计算锁死。

### 36. known-gaps 接入完整性判定（2026-11-06）

- **新增匹配模块**：`backend/app/services/known_gaps.py`。按
  `table` + 可选 `kind` + `since/until` + `symbols`/`symbol_prefixes` 匹配；
  多品种 issue 必须全部命中，避免用旧缺口掩盖新增品种；只有
  `status: accepted` 参与降级。
- **判定接入点**：
  - `data_integrity.accepted_gap / is_accepted / pending_issues`；
  - `integrity_check._repairable()`：accepted 不计 `repairable_count`、
    不进 `run_repair`；报告新增 `accepted` / `known_gap` / `accepted_count`，
    全为 accepted 时 `status="accepted"`；
  - `daily_health.assert_usable()`：accepted 条目不阻断计算；未登记
    `symbol_regression` 重新变为 blocking（去掉 11-06 的临时全量跳过）；
  - `record_scan / record_issues`：accepted 不写入状态文件；
  - boot 自检、日更 Step 0 / 收盘后复扫、实时行情门禁均先过滤 accepted。
- **登记项**：新增 `index-symbol-regression-2026-11-04`（31 只 fuyao
  不覆盖指数）与 `etf-lof-sparse-2026-10-30`（160~169 / 501 码段 LOF）；
  `index-fuyao-unsupported` 的 `since` 改为 11-04。
- **存量清理**：`scripts/ops/prune_integrity_state.py` 默认 dry-run，
  `--apply` 前自动备份。实测 524 条（ETF 485 / 指数 31 / 股票 8）全部为
  `symbol_regression`：99 条命中 accepted，425 条超出 7 天扫描窗口；清理后
  状态为 0，三族 `assert_usable` 放行。
- **验收**：`scan_recent_integrity()` 仍报 6 个坏分区（检测未削弱）；
  7 天自检报告 `status=accepted / accepted_count=6 / repairable_count=0`；
  全量后端测试 `4717 passed, 8 skipped, 1 xfailed`；前端类型检查通过，
  `DataIntegrityPanel` 6 条测试通过。

### 37. 少品种观测窗口、停牌容差与升级冲突面清单（2026-11-06 夜）

- **P0 根因**：`daily_health.record_scan` 无条件持久化扫描窗口内所有 issue。
  30 天自检会把 10-08 起的历史 `symbol_regression` 重新写回状态（实测 425 条），
  这些源缺口重拉补不回来，再次把 stock/etf 计算锁死。修复：
  - `record_scan` 只持久化自动修复窗口（`AUTO_REPAIR_MAX_LAG_DAYS=5`）内的
    `symbol_regression`；窗口外的从状态清理，仅保留在报告；
  - `assert_usable` 跳过过期 `symbol_regression`（防御旧状态文件）；
  - `_repairable` 对过期 `symbol_regression` 返回 False，不进修补队列；
  - 报告新增 `report_only` / `report_only_count` / `status="observed"`，
    前端显示「仅报告」而不是「待处理」。
  - 验收：真实数据 30 天自检 → 状态 0 条、`repairable=0`、三族
    `assert_usable` 放行；7 天报告 `status=accepted`。
- **停牌误报**：`scan_recent_integrity` 的少品种容差从绝对 3 只改为
  `max(3, 前一日品种数 × 1%)`。5570 只股票里 4 只停牌不再阻断；
  11-04 的 87/2176≈4% 仍能抓到。真实 30 天窗口里 ETF 10-30、11-02~11-05
  的 7~17 只缺口不再报；10-27/10-29 的 22~25 只（>1%）仍报但已超窗口，
  仅报告。
- **测试污染**：`test_integrity_symbol_repair.py::test_backoff_blocks_then_expires`
  改用 tmp JobStore，不再往真实 `data/job_store` 写 failed 任务；历史 26 个
  `test cleanup` 任务已移到 `/tmp/tsp-jobstore-test-junk-20261106`。
- **测试超时**：`test_data_integrity_api.finished` 的 3 秒 deadline 对 polars
  冷缓存重算过紧（HEAD 版本同样失败），改为 15 秒。
- **升级隔离**：新增 [`upgrade-manifest.yaml`](upgrade-manifest.yaml) 与
  [`upgrade-playbook.md`](upgrade-playbook.md)，把 24 个被修改的官方文件
  （`core_patches`，含 patch_points/tests）与 8 个新增后端模块、10 个运维脚本
  （`new_modules`）分开登记；`scripts/ops/upgrade_surface.py` 用 git 对比
  baseline，发现「改了官方文件但未登记」的隐性分叉。
- **验收**：后端全量 `4721 passed, 8 skipped, 1 xfailed`；前端
  `tsc --noEmit`、`DataIntegrityPanel` 7 条测试通过；升级清单 3 条结构测试
  通过，`upgrade_surface.py` 输出 `modified_core=24 / declared_core=24 /
  failures=0`。

### 38. 少品种容差口径统一、自检日历回退与升级审计修正（2026-11-06 23:30）

- **少品种容差只改了一半（新发现）**：`scan_recent_integrity` 已用
  `max(3, 前一日 × 1%)`，但 `partition_regression`（整分区写前守卫）、
  `is_regression` / `format_audit`（离线审计）、`pipeline_state.etf_coverage`
  （08:00 就绪告警）、`index_sync._end_etf_coverage_audit`（ETF 覆盖审计）
  仍是固定 3 只。后果：5570 只股票里 4 只停牌会拒绝整分区覆盖；2176 只 ETF
  里 4 只停牌仍会报「ETF 未就绪」。已统一走 `symbol_loss_tolerance(prev_rows)`，
  并加 3 条回归测试（写前守卫比例容差、ETF 覆盖 4 只停牌放行）。
- **30 天自检 `unconfirmed`（已修）**：`scan_recent_integrity` 新增
  `_scan_calendar()`，fuyao 日历不可用时读本地
  `data/trading_calendar/all.parquet`（只含开市日，覆盖 2006~2026-12-31）。
  节假日不再被列成「缺失待核实」；本地表过期时仍按原逻辑退化。
  实测 11-06/11-07 的 30 天 deep 扫描均 7 个 `symbol_regression`、
  0 个 `unconfirmed`；重启后重新自检报告
  `status=observed / uncertain_count=0 / report_only_count=6 /
  accepted_count=1`（10-26 回补后 report_only 降为 5）。
- **升级冲突面脚本误判 `custom/`（已修）**：`upgrade_surface.py` 的
  `CORE_GLOBS` 把 `backend/app/custom/**`、`frontend/src/custom/**` 也算成
  官方核心，二开目录改文件会被误报未登记。已增加 `CUSTOM_GLOBS` 排除，
  并加测试锁定；`upgrade-playbook.md` 增加「我们自己的功能在哪」分层清单。
- **历史 ETF 10-26 回补（已完成）**：dry-run 确认 LGDB 0 只、当日分钟K
  可重聚合 80 只；备份分区后写入 80 行（`source=gtimg_agg`），10-26 从
  2094 → 2174 行，缺口 96 → 16（1% 容差内）。10-08/10-19/10-21/10-27/
  10-29 的 LGDB 与分钟K均取不到，保持仅报告。注意 10-26 补齐后，10-27
  相对前一日缺口由 25 暴露为 105（57 只 508 + 23 只 180 + LOF），是真实
  缺口，不得用前一日价格冒充。
- **验收**：定向 86 passed；后端全量
  `4729 passed, 8 skipped, 1 xfailed`（251s）；`upgrade_surface.py`
  `modified_core=24 / declared_core=24 / failures=0`；`/health` ok，
  `blocking_assets=[]`。

### 39. 上游 v0.3.31 升级（2026-11-06）

- **原则**：官方实现为基线，本地只保留上游没有的能力；与上游重复的
  ETF 分钟分表实现直接删除，避免后续升级重复冲突。
- **合并面**：v0.3.30→v0.3.31 共 4 个上游提交、113 个文件；文本冲突仅
  `backend/app/services/kline_sync.py` 与 `backend/tests/test_minute_routing.py`。
- **本地增量（仅 3 处）**：
  1. `_realtime_snapshot_records()`：日K实时快照走偏好数据源，不绕过 provider
     直连 TickFlow；
  2. 分钟分区 canonical 列对齐 / 残缺分区保留（`_align_minute_columns`、
     `_read_minute_partition_wide`）；
  3. `_fetch_minute_single()` 的 gtimg 实时前置源。
- **删除的重复实现**：本地 ETF 分钟 `symbol=`→`date=` 迁移、null-datetime
  清理及 `test_minute_etf_routing.py`。依据：本机 `data/kline_etf_minute`
  无历史 `symbol=` 分区、446 个分区无 null datetime；官方 v0.3.31 已覆盖
  ETF 分表、混合同步、部分失败保留和窗口选择。
- **新增官方能力**：Lightweight Charts 个股详情、ETF 三位小数、自选按需
  补齐（`daily_bootstrap`）、ext 按日/日内粒度、开放个股详情 `ctx.ui`、
  `data_updated` SSE。
- **待办覆盖**：不解决 T1~T16 的数据完整性/覆盖根因；逐项评估见
  [`upgrade-v0.3.31-impact-2026-11-06.md`](archive/upgrade-v0.3.31-impact-2026-11-06.md)。
- **验证**：后端全量 `4758 passed, 8 skipped, 1 xfailed`；前端
  `tsc --noEmit` 通过、`vitest run` 643 条通过、`vite build` 通过。
- **提交**：`e0d59133`（升级与冲突收敛）+ `649ae519`（baseline）；
  `upgrade-manifest.yaml` baseline 已更新为 `e0d59133` / `v0.3.31`，
  `upgrade_surface.py` `failures=0`。
- **遗留**：官方 tag 尚未进入 `main` 祖先链；后续待办与新发现 bug 见
  [`handoff-2026-11-06-v0.3.31.md`](archive/handoff-2026-11-06-v0.3.31.md)。

### 40. 上游 v0.3.33 升级（2026-11-07）

- **先修谱系债（T0）**：v0.3.31 的官方 tag `ea4d38e0` 不是 `main` 祖先（本地
  `e0d59133` 是单父手工吸收）。直接 merge v0.3.33 会重放整个 v0.3.31 →
  91 个冲突块 / 121 个双方同改文件。处理：
  1. `45c68d9a` 快照提交工作区（78 个改动，含 D01–D19 + ext 快照版本化）；
  2. `git merge -s ours --no-ff v0.3.31` → `e7c23c38`，树完全不变
     （`git diff --quiet 45c68d9a HEAD` 通过），`HEAD..v0.3.31` 归零；
  3. 再 merge v0.3.33（`4f63c6cc`）→ 文本冲突降到 **5 个文件**。
- **5 个冲突的解法**：
  1. `api/kline.py`：保留本地 `phase` / `_phase_metadata` / `_resolve_live_used` /
     `_canonical_has_today`，在其上叠加上游 `quote_freshness`；latest 的
     `source` 仍保留 `live|enriched|none`；
  2. `services/ext_data.py`：采用上游重写的合并主干（`cast_df_to_schema` +
     `diagonal_relaxed` + 类型兼容校验），只保留本地 D19 的
     `_archive_snapshot_version` 前置归档与 `mark_ext_stale`；
  3. `services/quote_service.py`：先 `_fetch_etf_realtime_via_bridge()` 桥补
     ETF，再用补齐后的 `received` 算订阅缺口（避免重复拉 ETF）；
  4. `frontend/src/lib/api.ts`：`phase/as_of/is_final/quality_flags/live_used`
     与 `quote_freshness` 并存；`KlineDailyLatestResponse.source` 不收窄为
     `'live'|'none'`（后端 canonical 分支仍返回 `enriched`）；
  5. `frontend/src/lib/kline.ts`：只保留上游 `klineDateRange`，删除重复
     `cnToday`/`cnNowHHMM`，改为 `export { cnToday } from '@/lib/date'`。
- **合并中发现的静默语义问题（已修）**：
  - `test_quote_chain.py` / `test_quote_freshness.py` 补 `writer=`；
    canonical 只放昨日、今日走 live 层，并断言「canonical 同日分区不存在」；
  - `test_quote_demand.py` 补 `monkeypatch` 偏好，否则读本机真实
    `preferences.json`（fuyao）走错分支；
  - `api/kline.py` `_attach_ext` 改用 `ext_data.parse_ext_columns`（支持 `@09:20`）；
  - `frontend/src/lib/queryKeys.ts` 的 `EXT_DATA_QUERY_PREFIXES` 补
    `limit-ladder` / `alerts` / `abnormal-overview` / `abnormal-intraday`；
  - `pages/Indices.tsx` 的 `defaultRange()` 改用 `klineDateRange()`，
    `prevClose` 只在 `selectedIdx > 0` 时取前一根（不再用「倒数第二根」冒充）；
  - `lib/date.ts` 的 `cnToday(now = new Date())` 支持参数化调用方；
  - `dailyTailExtend.ts` / `minuteTailExtend.ts` 新增「ETF 缺 `quote_ts` 导致的
    unknown 不阻断尾部修补」窄兜底（`stale/delayed/missing` 与股票 unknown 仍阻断）。
- **本次新修（审计发现）**：
  - `api/kline.py` 的 `phase=live` / `phase=canonical` 两个**提前返回分支**漏了
    `quote_freshness`，导致空结果时前端拿不到时效原因。已补，并加参数化回归
    测试 `test_daily_empty_branches_still_carry_quote_freshness`。
  - `scripts/ops/upgrade_surface.py` 有三处分类缺陷，导致审计刷出 92 条假 FAIL：
    1. 把「上游此刻没有该文件」的本地新增一律当成「改了官方文件」；
    2. 把只有权限位差异（本地整树 755 vs 上游 644）算作内容分叉；
    3. 对 `new_modules` 已声明的本地独占文件仍要求登记 `core_patches`。
    已改为按「上游是否存在 + 内容是否真的不同」判定，并新增 `本地新增` 计数。
  - `frontend/src/custom/signals/Signals.numeric-right.test.tsx` 用固定
    `setTimeout(120)` 等异步查询：串行必过、并行必挂（全量 100 文件抢同一个
    event loop）。改为条件轮询 `waitFor`，等待时长跟随实际完成时间。
- **`docs/upgrade-manifest.yaml` 重建**：旧清单把 10 个**上游不存在**的文件
  （`api/s10_premium.py`、`api/trades.py`、`services/s10_momentum.py`、
  `services/pipeline_state.py`、`services/intraday_persist.py`、
  `lgdb_backfill_lof_etf.py`、`lgdb_daily_ext_backfill.py`、
  `scripts/ops/eltdx_gateway.py`、`scripts/trading/scripts/system_health_check.py`、
  `docs/scripts/gen_data_dict.py`）登记成 `core_patches`，属于分类错误；
  已移入 `new_modules`。清单现为 `core_patches=66` / `new_modules=58`。
- **验证**：后端全量 `4934 passed, 8 skipped, 1 xfailed`（+129，上游新增测试）；
  前端 `tsc --noEmit` rc=0，`vitest run` 100 files / 682 tests passed（并行模式）；
  `git diff --check` rc=0；`upgrade_surface.py --baseline 4f63c6cc` FAIL=0。
- **已知数据缺口（非本次引入）**：ETF enriched `quote_ts` 实测 2179/2179 全空，
  指数 560/568 空 → 盘中 freshness 只能是 `unknown`，已在前端做窄兜底；
  根治需后端给 ETF 补时间戳，记录为后续待办。
- **剩余观察项**：`MiniIntraday` 未复用 `intradayScale`，迷你分时与详情分时轴
  语义不一致（本次不修）。

## §36 分钟K 成交量单位：LGDB 配置漏转 + gtimg 科创板漏转（2026-11-08）

### 36.1 问题

`kline_minute.volume` 契约是「手」。2026-11-08 全表对账（逐分区 `sum(volume)`
与同日 `kline_daily.volume` 相比）发现两类分区写成了「股」，量级整体放大 100 倍：

| 分区特征 | 分区数 | 行数 | 根因 |
|---|---|---|---|
| `source IS NULL` | 48 | 24,695,132 | `lgdb.yaml` 的 `minute`/`full_minute` 漏了 `volume: value / 100` |
| `source='gtimg'` 且 688/689 | 16 | 1,051,095 | `gtimg_minute.fetch_mkline_ohlc` 直接取 `bar[5]` 当手 |

受影响区间比最初报告的更广：除 `20260910–20260923`、`20261027–20261106`，
还包括 `20260824–20260929`（每日 1~3 只）与 `20261016–20261026`（科创板 617 只）。

### 36.2 根因

1. **`data/data_sources/lgdb.yaml`**：`daily` / `realtime` 都写了
   `transforms.volume: "value / 100"`，唯独 `minute` / `full_minute` 只转 `datetime`。
   LGDB 分钟K 原始 `volume` 是「股」（实测 600519 2026-11-06 全天 4,282,700），
   直接落库就放大了 100 倍。
2. **`services/gtimg_minute.py`**：模块注释曾断言「mkline volume 全板块手」，
   依据是 688698 单根收盘量的推算。2026-11-08 用「全天 mkline 量 vs 日K量」重测
   后发现只有 688/689 是「股」（×100），其余股票与 ETF 都是「手」（×1）。
   同模块的 `_minute_qt_vol_to_hand()` 早已写好科创板 ÷100，但**从未被调用**——
   `fetch_mkline_ohlc` 直接取了 `bar[5]`。

### 36.3 修复

- `lgdb.yaml`：`minute` / `full_minute` 补 `volume: "value / 100"`。
- `gtimg_minute.py`：`fetch_mkline_ohlc` 改为经 `_minute_qt_vol_to_hand(bar[5], bare)`
  归一；同步更正模块注释里「全板块手」的错误结论与实测依据。
- 新增 `scripts/ops/repair_minute_volume_unit.py`：按
  `(分区, source, 板块)` 用日K交叉验证 `ratio = Σminute / daily`，
  `ratio∈[50,200]` 才整组 ÷100（不做数值启发式）；`--audit` / `--dry-run` /
  `--apply`（自动 tar 备份）三档，写入复用 `_write_minute_partition` 的
  单写者守卫与原子替换，幂等。

### 36.4 第二道闸：为什么不能只看「与日K 差 100 倍」

`ratio ≈ 100` 有两种成因，只有第一种该修：

| 成因 | `Σamount / Σvolume` 是否落在当日 `[low, high]` | 处理 |
|---|---|---|
| 分钟量是「股」 | 是 | ÷100 |
| **日K 的 amount 被放大 100 倍** | 否（`≈100×股价`） | **不动**，错在日K |

实测反例（若不加这道闸就会被改错）：`600010.SH` 2025-10-14 分钟
`Σamount/Σvolume = 3.00`，落在当日 2.88~3.07 内 → 分钟数据本来就对；
而日K `amount/volume/100 = 300.33`，是日K 的 amount 错了 100 倍。
同理 `601868.SH` 2026-03-12、`000725.SZ` 2026-05-22/05-26/05-27/06-05/06-08。

脚本因此同时统计 `shares_confirmed`（`amount/volume` 在区间内）与
`lots_confirmed`（`amount/(volume×100)` 在区间内），前者过半才修；
后者过半单独列为「错在日K」，只报告不改。

### 36.5 验证与执行结果

- 新增 `tests/test_gtimg_minute_volume_unit.py`（科创板 ÷100、非科创板不变、
  额差分合并不改口径）与 `tests/test_custom_minute_config.py` 两个 LGDB 契约测试；
  回滚修复后 5 条测试转红，恢复后转绿。
- `pytest -k "minute or gtimg or custom"`：**659 passed, 1 skipped**。
- 临时副本演练：`2026-11-06` / `2026-10-16` / `2026-09-10` 三区修复后，
  分钟 VWAP 命中率由 0~87.8% 升到 **99.6~100%**，`amount` 0 行变化。
- **2026-11-08 13:47 已对真实数据执行**（周日，无盘中写入窗口）：
  `--apply` 修复 **49 个分区 / 25,746,227 行**，
  备份 `data/backup/minute_volume_unit-20261108-134703.tar.gz`；
  复跑 `--audit` 待修 **0 组**（幂等）。
- 修复后全表复检：`source` 为空的分区 `amount/volume/100 ≈ close` **100.0%**
  （102,022/102,022 标的），与日K 成交量比值全部落在 ~1，`still_100x = 0`。
- 服务已于 13:50 重启，进程内实测 `minute`/`full_minute` 转换生效
  （156,100 股 → 1,561 手）。

### 36.6 不在本次范围（已确认是别的缺陷）

- **日K `amount` 被放大 100 倍**：全表 6504 个日K分区中 12 个分区共 35 行
  （`600010` 2025-10-14、`601868` 2026-03-12、`000725` 5 天等）。这些行
  分钟数据正确、日K amount 错，属 fuyao/LGDB 日K 写入侧问题，需另开单。
- **LGDB 分钟原始量自身放大**：`605128` 2026-03-03 等 22 个 (分区, 标的) 组，
  LGDB 原始 `volume` 就是 `amount/close` 的 100 倍，分钟 VWAP 因此落在
  当日区间外。脚本归入「需人工确认」，不动 —— 修了反而会错。
- `kline_etf_minute` 已核对无此问题（`source` 无 null，ETF mkline 为「手」，
  与日K 比值 100% 落在 ~1）。

## §37 AxData 插件补齐 `adj_factor` / `depth5` / `financial`（2026-11-09）

### 37.1 问题

AxData 插件的 `plugin.yaml` 只声明了 `daily` / `realtime` / `minute` / `full_minute`，
设置页的「除权因子 / 五档盘口 / 财务数据」三项看不到 AxData 候选 —— 与
「AxData 是 lgdb + fuyao 的合体版」这个定位不符。原因是早期结论
（`adj_factor` 一律不可用）基于 AxData 现成的两个因子接口，没有继续找第三条路。

### 37.2 复权因子：三个通道实测，只有第三条能用

| 通道 | 实测结论 |
| :--- | :--- |
| `stock_adj_factor_lgdb` | `event_multiplier` 只有 **3 位小数**；且**漏配股** —— 99 条配股事件里 **98 条** `mult=1.0`，会让 92 只股票复权价错 |
| `stock_adj_factor_tdx` | 日频前复权因子反推单事件倍数差 **1e-4 ~ 1e-2**，远超 `_merge_adj_factor_store` 的 `1e-9` 阈值 → 每次同步都误判「因子变了」，触发全市场 enriched 重算 |
| **事件 dump + 交易所公式** | ✅ 与 fuyao 同一口径 |

第三条路需要在 AxData 侧新增 `stock_adj_factor_fuyao`（同花顺
`adjustment-factors` 全市场 dump 的透传接口）：只输出**每股口径事件明细**
（`dividend_per_share` / `per_share_bonus` / `allotment_ratio` / `allotment_price`），
**不在 AxData 里推导因子** —— 交易所参考价需要除权日前收盘，AxData 没有与调用方
同源的原始日K。因子推导留在 TSP。

### 37.3 TSP 侧：前收盘必须用本地 `kline_daily`

先按「AxData `daily` 取前收盘」实现，全量对拍 41,223 条 fuyao 计算行只到
**98.7%**（40,626/41,153）。定位到两条 `daily` 的硬缺陷：

1. **停牌期空洞**：`000825.SZ` 2018-04-16 ~ 2018-09-14 整段缺失，除权日
   2018-07-10 只能回看到 2017-06-30 的收盘 → 因子 1.0584，正确值 1.0417；
2. **代码复用错配**：`302132.SZ` 2014 年收盘是重组前旧标的的 5.6 元档，
   TSP 本地是 17.22 元。

改成读本地 `data/kline_daily`（一次 `scan_parquet` 投影 3 列 + 标的下推，
1,570 万行 2.6s）后：**41,161/41,181 逐位一致（99.95%）**，余 42 条是本地无该
标的 K 线，另有 20 条是 **fuyao 自身配价缺陷**（存的 `prev_close` 不是前一交易日
收盘，如 `600704.SH` 2020-06-11）。

### 37.4 性能与精度取舍

- 逐事件版本 `adj_factor_from_events` 对每个事件重排整条序列（O(n²)），全市场
  要 66s → 改成 `bisect` 定位（35s）；
- 再改成 `join_asof` 定位 + 逐事件标量精算（`mapping.adj_factor_from_frame`）→
  **14.7s**。**参考价与比值刻意不整体向量化**：polars 的向量化除法与 Python 标量
  在 1 ULP 上会差（实测 9/118 行差 2e-16），而下游 `_merge_adj_factor_store`
  拿 1e-9 做阈值，1 ULP 会让这些标的被误判「因子变了」并触发 enriched 重算。

### 37.5 其余两项

- `depth5` 走 `stock_order_book_tdx`（200 码/批），量单位**手**直接透传；
- `financial` 五表映射到与 fuyao 相同的 canonical 列（`metrics` 走
  `stock_financial_indicators_fuyao`，`cash_flow` 走新浪长表，`shares` 走巨潮）。

### 37.6 验证

- TSP 全量 `5,088 passed`；AxData 全量 `1,678 passed`；
- 设置页 `/api/settings/capability-matrix` 七项能力全部出现 `axdata` 候选；
- `test_dataset` 五项试拉均有数据（`adj_factor` 17 行 / `depth5` 2 行 /
  `financial` 2 行 / `daily` 42 行 / `realtime` 2 行）。

## §38 AxData 分钟流式入口 `iter_minute`：对齐 v0.3.34 源内分批契约（2026-11-09）

### 38.1 问题

v0.3.34 把分钟请求的「分批 / 分页 / 限频 / 有界输出」从 `kline_sync` 移到数据源
（`StreamingMinuteProvider.iter_minute`，见 `data_providers/minute_stream.py`）。
宿主只消费有界帧，边拉边落盘；缺 `iter_minute` 的源由 `LegacyMinuteAdapter`
兜底成「一次性整帧」。

AxData 原先只有 `get_minute`，升级后会自动落进适配器分支 —— **不报错但退化**：
全市场分钟同步重新变成整表攒内存，中途重启丢掉整轮进度（正是 v0.3.34 要修的
`2026-09-30 4h 进度归零` 场景）。

### 38.2 改法：照上游 tdxquant 的范式，`iter_minute` 作主实现

`get_minute` 不再自己写循环，改为收集 `iter_minute` 的帧后 `concat`。这样只有
一份分批逻辑，不会出现「流式与非流式口径漂移」的技术债：

- 分批口径仍由源决定：`MINUTE_SYMBOL_CHUNK = 300` × 单日窗口，宿主不二次拆批；
- 空日 / 空块**不产帧**（宿主无需判空即可落盘），与 tdxquant 一致；
- 请求失败**上抛** `ProviderRequestError`：历史同步要把该轮标记失败，不能当
  「无数据」静默跳过全市场（与 `get_intraday_batch` 的如实返空语义区分开）。

`asset_type` / `freq` 的非 1m 分支保持原样：告警后返回空，不伪造聚合。

### 38.3 验证

- `test_axdata_provider_minute.py` 15 passed（新增 3 条：逐帧产出、去重后分块、
  失败上抛）；
- 合并 v0.3.34 后实测 `with_minute_stream(AxDataProvider)` 返回**原对象**
  （`is` 同一实例），确认走原生 `iter_minute` 而非 `LegacyMinuteAdapter`；
- 端到端（真实 provider + 宿主 `sync_minute_batch`）：两日窗口 → 2 次请求、
  `on_segment` 收到 1 帧 242 行并立即落盘，流式路径按契约返回空帧。

### 38.4 与上游测试的两处适配（不是绕过校验）

v0.3.34 新增的 `test_minute_provider_stream.py` 与本仓既有的分钟落盘契约有
两处不一致，升级时按**本仓契约**适配该测试，而不是放宽生产代码：

| 上游测试写法 | 本仓契约 | 适配 |
|---|---|---|
| `_write_minute_partition(frame, dir)` 不传 `writer` | 写 canonical 表必须显式声明 writer（D03 单写者守卫，`_assert_writer`） | 补 `writer="minute_pipeline"` |
| 按 8 列断言 `repo.get_minute()` 结果 | 落盘统一补第 9 列 `source`（`_MINUTE_CANONICAL_COLUMNS`） | 断言前 `.select(frame([]).columns)` |

两处差异都源自**本地先于上游引入的约束**（v0.3.33 及更早即已存在，上游 v0.3.34
仍是 8 列、无 writer）。因此 `writer` 参数与 9 列契约都保留，不向上游回退 ——
回退会拆掉单写者守卫和残缺分区补列，属于实打实的功能退化。

> 升级复核提示：下次上游再改 `_write_minute_partition` 或分钟 canonical 列时，
> 这两个适配点会再次触发。改完先跑 `test_minute_provider_stream.py` +
> `test_canonical_writer_identity.py`，再跑全量。

### 40. 上游 v0.3.34 升级（2026-11-09）

**合并**：`git merge --no-ff v0.3.34` → 提交 `9f0531de`。上游 7 个提交，
文本冲突 **3 个文件**（比 v0.3.33 的 5 个更少）：

| 文件 | 冲突点 | 处理 |
|---|---|---|
| `data_providers/custom/provider.py` | 上游把 `get_minute` 改成生成器 `iter_minute` + `_fetch_minute_dataset` 收集器 | 采用上游结构；把本地「按 `_MINUTE_SCHEMA` 补 8 列」逻辑挪进收集器（新增 `_align_minute_columns`） |
| `services/kline_sync.py` | 上游把分批/分段/限速下放数据源，删除核心内分批与 gtimg 前置源 | 采用上游 `sync_minute_batch`（交给源）；**保留** gtimg 实时前置源（在 `_fetch_minute_single`，未被冲突波及）、`_assert_writer`、`_MINUTE_CANONICAL_COLUMNS`、`_read_minute_partition_wide` |
| `frontend/src/pages/Indices.tsx` | 上游把图表引擎统一为 `LightweightDaily`/`LightweightIntraday` | 采用上游组件；保留本地 `klineDateRange`（修过 UTC 时区问题） |

**上游新增模块**（原样吸收）：`data_providers/minute_stream.py`（`RequestPacer`、
`LegacyMinuteAdapter`、`iter_minute_frames`）、`data_providers/minute_normalizer.py`
（`CANONICAL_MINUTE_COLS`、`_enforce_minute_beijing_wallclock` 等从 `kline_sync` 迁出）、
`tickflow/request_guard.py`（`_sdk_call_with_deadline`）。

**测试适配 3 处**（均为本地契约先于上游，不是绕过校验）：

1. `test_minute_provider_stream.py`：写 canonical 补 `writer="minute_pipeline"`（D03 单写者守卫）
2. `test_minute_provider_stream.py`：断言前按 8 列对齐（本地落盘多 `source` 列）
3. `test_fuyao_historical_batch.py`：指数走 `get_index_daily` 的 historical 端点（本地二开补齐的扶摇指数能力），`single_calls` 不再为空

**验证**：后端 `5171 passed, 8 skipped, 1 xfailed, 0 failed`；`tsc --noEmit` 通过；
`pnpm test:indices` 通过；`pnpm build` 成功；升级面审计 66 个官方文件改动全部已登记；
服务重启后 `/health` 返回 `version: 0.3.34`，7 个能力路由全部「可用」。

### 41. 遗留待办（v0.3.34 升级后）

按优先级排列。T1 已实施，其余**已定位、未实施**：

| # | 问题 | 位置 | 影响 | 建议 |
|---|---|---|---|---|
| ~~T1~~ | ~~`minute_refresh` 读 `kline_minute`（canonical）但写 `kline_minute_live`，盘中 canonical 不存在 → 判据恒为「需全天修复」~~ | `services/minute_refresh.py:257` | 2026-11-09 实测空转 190 轮，增量轮一次未跑 | **已完成**：`_today_coverage_lag_minutes()` 改为 live 优先、canonical 回退，`_select_mode()`/阈值语义未动；补 3 个回归测试 |
| T2 | `minute_refresh` 的数据源 AxData `minute` 表盘中为空（盘后才 ingest） | `plugins/axdata/provider.py:737` `get_intraday_batch` | 即使修好 T1 仍无数据 | 需 AxData 侧提供盘中可读表，或改走 gtimg |
| T3 | `intraday_persist` 全市场一轮 4.5~5.5 分钟（7330 只 × 单请求） | `services/intraday_persist.py`、`jobs/daily_pipeline.py:1773` | 列表页分钟K延迟 = 一轮耗时 + 5 分钟周期 | 股票段改读 AxData 批量，只保留 ETF/北交所走 gtimg |
| T4 | TSP 分钟 live 表是否保留 | `schema_registry.py:508`、`data_catalog.py:76` | 决定 T1/T3 的改法 | 待用户决策：回退上游单表模型，还是保留分层 |
| T5 | AxData `minute_live` 不含 ETF/LOF | `axdata/apps/api/intraday_routes.py:_stock_pool` | TSP 若改读 AxData 会缺 2173 只 ETF | 已确认「不拆表、ETF 应在同一张表」，需在 AxData 仓库实施（另开会话） |

> T1~T3 的实测依据：2026-11-09 日志（`全量分钟[全天修复] 本轮返回空数据` 190 次）、
> `kline_minute_live` 5573 只 × 241 根、`kline_etf_minute_live` 2173 只 × 241 根、
> gtimg 单轮 4分48秒~4分55秒（14:01→14:06、14:31→14:36）。

> **T1 验证**（2026-11-09）：`tests/test_minute_refresh.py` 新增 3 例——canonical 无当日
> 分区 + live 有 → `increment`、live 比 canonical 新 → `increment`、仅 canonical 有 →
> `increment`；修复前两例失败（`full`），修复后通过。相邻套件 101 passed，全量
> `5175 passed, 8 skipped, 1 xfailed`；服务已重启（`/health` = 0.3.34）。
> 盘中 canonical 存在时 `lag` 仍按 live 最新 `datetime` 计算，收盘后为自然滞后 → `full`，符合原语义。

## §39 audit-2026-11-09 修复：分区命名兼容 / 分钟 source / 路由文档 / .env 权限（2026-11-10）

外部审核（audit-2026-11-09）提出 3 个 P1 + 5 个 P2。本节登记**代码与配置层的实际改动**，
每条都附实测口径；未实施的项与理由见 §39.6。

### 39.1 P1-1 日K分区「首写流命名」导致当天数据不可见

**根因**：`services/kline_sync.py::_persist_daily_chunks` 在分区**首次写入**时直接落
`part-stream-{i}.parquet`，只有同一分区第二次追加才合并回 `part.parquet`。读取侧
（`tickflow/repository.py::_partition_dates`、enriched 刷新、分钟分区、扩展表、回测、
运维脚本）一律只认 `part.parquet`，于是「只同步过一次的交易日」对所有读取点不可见。

**改法（读取侧兼容，写侧不动）**：在 `tickflow/repository.py` 新增统一入口，凡「该分区
有没有数据」一律走它：

| 函数 | 语义 |
|---|---|
| `partition_parquets(day_dir)` | 返回分区内全部 `part*.parquet` |
| `partition_has_data(day_dir)` | 是否有任意数据文件 |
| `partition_day_files(base, day)` | 按 `date=` 名称取某日文件 |
| `partition_signature(day_dir)` | 扩展表缓存签名的按文件元组 |

替换的读取点：`repository.py`（`_partition_dates`、enriched 刷新三处、`_restore_missing_latest_rows`、
`get_live_enriched_day/range`、分钟分区四段）、`services/mining_preflight.py`、`backtest/factor.py`、
`factors/ext_factors.py`、`custom/assistant/tools.py`、`api/ext_data.py`（5 处存在性判断 +
7 处 scan）、`plugins/axdata/provider.py`（新增 `_local_daily_files`）、`scripts/ops/premarket_facts.py`、
`scripts/daily_data_report.py`、`scripts/trading/scripts/system_health_check.py`。

**坑**：`api/ext_data.py::_partition_date()` 返回的是 **str**，不能传给签名要求 `date` 的
`partition_day_files`；该处直接用 `partition_parquets(base / f"date={day}")`。

**实测**：用生产函数 `_persist_daily_chunks` 真跑一次首写，磁盘上只有
`part-stream-0.parquet`，而 `_partition_dates` 立即返回该日、`partition_day_files` 读到 2 行
—— 修复前这两个读取点均为空。

### 39.2 P1-2 分钟K `source` 列恒为 null

**根因**：`data_providers/minute_normalizer.py::CANONICAL_MINUTE_COLS` 只有 8 列（不含
`source`），归一函数末尾 `df.select(keep)` 把上游帧里的 `source` **裁掉**；落盘层
(`_align_minute_columns`) 再补一列 null，于是「来源」信息在归一这一刻永久丢失。
`AGENTS.md` 与健康检查依赖 `source` 判分钟线缺口，判据随之失效。

**改法**：`CANONICAL_MINUTE_COLS` 补 `source`；`_normalize_minute` 在 `keep` 之前把入参
`source` 落成实体列（缺列 `pl.lit(source)`，已有则 `fill_null`，不覆盖上游自带值）。
自定义源侧 `data_providers/custom/provider.py` 的 `_MINUTE_COLUMN_ORDER` / `_MINUTE_SCHEMA`
同步补 `source`，`_normalize_minute` / `_align_minute_columns` 增加**可选**
`source` 参数（`_iter_minute_dataset` 与 `_fetch` 传 `self.name`）。

**坑**：不能在 classmethod 里直接读 `cls.name` —— `name` 是实例属性，测试直接调
classmethod 会抛 `AttributeError: type object 'GenericHTTPProvider' has no attribute 'name'`。
这正是把 `source` 做成显式参数、默认 `None` 的原因（默认不改行为，类级调用照旧）。

**历史数据**：存量分区里 `source` 仍为 null，`_align_minute_columns` 的补列逻辑不变
（保行不删列）；本次只保证**新写入**的行带上来源。

### 39.3 P1-3 AGENTS.md 数据源表滞后一周

2026-11-09 23:57 六项路由（`daily`/`realtime`/`financial`/`minute`/`full_minute`/`depth5`）
已全部切到 axdata，而 `AGENTS.md` 仍写 fuyao/LGDB。已重写该表，并明确「生效路由只认
`data/user_data/preferences.json`，不要从文档抄 provider 名」，同时给出机器可核对的入口：

```bash
backend/.venv/bin/python scripts/ops/probe_data_routing.py --check
```

探针把实际路由与 `docs/agent-facts.yaml` 的 `data_source.routing.probe_values` 逐字比对，
不一致即退出码 1。`agent-facts.yaml` 同时新增该 `probe_values`（`probe: command`），
`memory_audit.py` 报 OK。健康检查 `system_health_check.py` 的 G1 原先直接解析 note 文本，
note 改写后解析 0/6 报 FAIL；已改为优先读 `probe_values.value`（note 仅作 fallback）。

### 39.4 P0 `.env` 权限过宽

仓库根 `.env` 与 `.env.bak-20261013-225208` 原为 `-rwx---r-x`（其他用户可读），均已
`chmod 600`；二者都在 `.gitignore` 内（`.env`、`*.bak-*`）。`.env.example` 无密钥，保持 644。

### 39.5 验证

- 后端全量：`5186 passed, 8 skipped, 1 xfailed, 0 failed`（464.52s）。
- 新增 `tests/test_partition_stream_naming.py`（9 例，含两条直接调生产写入函数的端到端）；
  `tests/test_minute_timezone_contract.py` 增 2 例；`test_minute_routing.py` /
  `test_minute_provider_stream.py` / `test_intraday_monitor_signals.py` 按新契约调整期望列。
- 服务重启后 `/health` 返回 `status: ok`。

### 39.6 未实施项（记录理由，避免下次重复争论）

| 项 | 为什么不改 |
|---|---|
| 把 `_persist_daily_chunks` 改成首写即写 `part.parquet` | 属上游行为，改它会在下次升级时冲突；读取侧兼容能覆盖所有入口，成本更低、回退更容易 |
| 回填存量分区的 `source` | 原始来源信息未落盘、无法事后还原；伪造一个值比 null 更糟 |
| 消除 `full_minute` 指向 lgdb 的语义问题 | 与本次审核无关，属「41. 遗留待办」T2 的范围 |

## §42 ETF 日K 少品种：canonical 补齐 live 独有品种 + 修补链路不再降级 symbol_regression（2026-11-10）

### 42.1 现象

2026-11-10 09:21 的日K自检修补作业 `307693ca14`（`realtime_gate` 触发）8 秒失败：

```
[日K数据自检] 检查日K 63/63
[完成] 自检完成: 6 个待处理分区
[计算技术指标] 重算ETF 2026-11-09 起的受影响指标
[计算技术指标] 受影响股票指标 1/1
修补后仍有 1 个问题, 请查看同步日志和数据源状态
```

`integrity_check.py` 的 `run_repair` 在再自检后仍有 `repairable_count=1`，抛
`RuntimeError`。那 1 个问题是 **ETF 日K `2026-11-09` 较 `11-06` 少 102 只（容差 21）**。

### 42.2 三层根因

| 层 | 事实 |
| :--- | :--- |
| 主源断供 | **断点在 LGDB 日k 表本身**，不在 axdata 也不在 TSP：link 是 `LGDB 日k（.15:7899 供 axdata / .10:7899 供 TSP 桥）→ axdata daily（只直连 .15 复制，见 `axdata/docs/stockdb-integration.md`）→ canonical`。`日k:508001:20261109` 在 **`.15` 与 `.10` 两台都返 `[]`**，`日k:510300:20261109` 两台都有 → axdata 是忠实镜像。断供起点 `2026-10-08`（国庆后首个交易日）：`2026-09-30` 仍是满覆盖 **59 / 27**，`10-08` 起只剩 **6 只**（508000 / 508017 / 180102 / 180203 / 180301 / 180603），`86 − 6 = 80` 与缺口数完全对上；单只全历史止于 09-30（508001.SH 1283 行、180101.SZ 1280 行）。**注：canonical 在 10-23~11-06 有 59/27 是 gtimg 直写 canonical 的老路径掩盖了缺口，不是 LGDB 恢复**。定位过程纠正两次：先误判「axdata 长期不含」（只看两天外推），再误判「axdata 是独立源」（没查复制关系） |
| 转正路径断裂 | 2026-11-07 起盘中聚合只写 `kline_etf_daily_live`，canonical 只由日K源写入。这 80 只当天只在 live 里，canonical 永远拿不到 → **每个交易日都少约 80 只**，而 canonical 有分区后读取端又忽略 live |
| 修补链路自锁 | `run_repair` 开头「逐日重读以区分取数与仅需重算」用 `inspect_daily_partition` 判，而少品种是**跨日比较**，单分区检查必然判它没问题 → 把 `needs_raw` 降成 `False` → `_known_issues` 给出 `kind="recompute"` → `plan_daily_repair` 直接跳过 recompute → **整个修补一步取数都没做**，重算完指标再自检，同一个问题照样在 |

102 只的构成：57 只 508 REIT + 23 只 180 封基（**数据在 live 里，可补**）+ 22 只 LOF/低流动性品种
（axdata、gtimg 历史日K、gtimg 当日分钟聚合三源都没有 11-09 的 bar，其中
`502006.SH` / `511820.SH` / `515160.SH` 在 11-02~11-06 每日都有成交、11-09 独缺，
推断当日无成交）。

### 42.3 修复

1. **canonical 补齐 live 独有品种**（`index_sync.py`）
   `sync_and_persist_etf_daily` 拆成「正式同步 + 补齐」两步，新增
   `_promote_live_only_rows()`：对 canonical **已存在且非空**的日期，把 live 里
   canonical 没有的品种按 `source=gtimg_agg` 合并进 `kline_etf_daily` 与
   `kline_etf_enriched`。只增不减、幂等；canonical 无该日分区时不创建（整日官方
   口径仍由正式同步负责，不用盘中聚合顶替）。
2. **修补链路不再降级 `symbol_regression`**（`integrity_check.py`）
   把那段逐日重读抽成 `_refresh_known_issues()`，对 `symbol_regression` 直接跳过，
   保留「原始日K未修」标记，让 `plan_daily_repair` 真的去取数。单分区能判的
   其他 kind 照旧降级为「仅需重算」。

### 42.4 数据处置（一次性）

- 备份：`data/integrity_backups/etf-live-promote-20261110093920/`（日K 与 enriched 各一份）。
- 从 `kline_etf_daily_live` / `kline_etf_enriched_live` 并入 80 行：
  canonical 日K `2093 → 2173`，enriched `2093 → 2173`。
- 一致性：80 只全在 508/180 码段；与 canonical 重叠的 2093 只 `close` 最大差
  **0.004**（同日同源重聚合，不是伪造）；`180101.SZ` 11-09 close=1.426 与 gtimg
  历史日K独立核对一致。
- 残留 22 只登记为 `known-gaps.yaml` 的 `etf-no-bar-2026-11-09`：**单日
  （`since=until=2026-11-09`）+ 精确 22 个代码**。已知缺口是 all-match 语义，因此
  逐只列出而不是复用 `etf-lof-sparse` 的码段，11-10 及以后不再自动接受。
- `daily_integrity_state.json` 里 11-09 的 80 条 `needs_raw=False` 残留条目（重复
  扫描后留下、`assert_usable` 仍会拦）已按修补完成语义 `daily_health.complete()`
  清理，状态归零。

### 42.5 验证

- 30 天自检：`status=observed / issues=6 / repairable=0 / accepted=2 /
  report_only=4`（11-09 由 `repairable` 变 `accepted`）。
- `stock` / `etf` / `index` 三族 `assert_usable` 全部放行；
  `daily_integrity_state.json` 条目 0。
- 生产数据上 `_promote_live_only_rows()` 返回 0（已补齐后幂等）。
- 新增 `tests/test_etf_live_promotion.py`（5 例：只增不减 / 幂等 / live 是子集 /
  不创建 canonical 分区 / enriched 同步补齐）与
  `tests/test_integrity_known_issue_refresh.py`（4 例：少品种保留 `needs_raw` /
  其他 kind 照旧降级 / 能进修补计划 / 过期观测不被改写）。
- 后端全量：`5195 passed, 8 skipped, 1 xfailed`（539.78s）。
- 服务重启后 `/health` `status=ok`（v0.3.34）。

### 42.6 未做（记录理由）

| 项 | 为什么不改 |
|---|---|
| 让 LGDB 恢复 508/180 | **断点在 LGDB 日更 ingest**（两台实例同缺），属数据源问题，按红线未获同意前不动。补齐暂走 gtimg 聚合 |
| 回补 `10-08~10-22` + `10-27` 的历史洞（960 行次） | 需改历史 canonical 分区，按规矩要先备份 + dry-run。其中 640 行次（10-14~10-22、10-27）分钟K 齐全可聚合；320 行次（10-08~10-13）连分钟K 都只有 ~282 只，本地无法重建，只能等 LGDB 补数 |
| 给 3 只「无成交」品种造 bar | 无成交即无 bar，造出来就是伪造；已按单日精确缺口登记 |
| 把「已登记缺口品种」从少品种计数里剔除后再比 1% 容差 | 会改变全表检测语义（一次改动波及日更 Step 0、写前守卫、08:00 就绪告警），本次先按单日登记收口，留作后续评估 |

## §43 盘中分钟落盘取数源切到 AxData `minute_live`（2026-11-10）

### 43.1 动机

`intraday_persist` 每 300s 一轮直连 `qt.gtimg.cn` 逐只拉 5 分钟 K：7330 只 × 40 线程
≈ **4~5 分钟/轮**，几乎跑满 300s 间隔，抖动直接变成数据空洞；ETF/北交所覆盖率差。
AxData 已把同一份腾讯分钟数据按 300s 落进本地 `minute_live`，TSP 无需再逐只拉一遍。

### 43.2 改动

| 文件 | 改动 |
| :--- | :--- |
| `services/intraday_persist.py` | 新增 `_fetch_axdata_rows()`（300 只/块 × 5 线程、显式 `limit=100000`、`count >= limit` 判截断）；`_fetch()` 改为 axdata 主源 → 未覆盖回落 gtimg → 仍失败走 buffer。`source_stat` 按行内 `source` 分桶，返回体新增 `fetch_source` / `fetch_stat` |
| `plugins/axdata/mapping.py` | `minute_from_rows()` 向量化：代码/时间归一只对去重后的键做再 `replace_strict` 映射回全表；`vol_unit` 校验与丢弃规则不变。20,243 行 0.37s → 0.041s，输出与逐行实现 `equals()` 逐位一致 |
| `plugins/axdata/client.py` | `query()` 的 `limit` 支持 `None`，且**必须显式发 `"limit": null`**（见 43.4 坑 1） |
| `services/preferences.py` | 新增 `INTRADAY_MINUTE_SOURCES`、`get_intraday_minute_source()`（默认 `axdata`）、写入分支拒绝非法值 |
| `api/settings.py` | `RealtimeMonitorConfigIn` 增 `intraday_minute_source`；`GET /preferences` 回显 |
| `tests/test_intraday_persist_etf.py` | 历史用例固定 gtimg 语义；新增 axdata 主源 / 缺失回落 / 整体故障回落 / 截断回落 / 查询参数 5 例 |
| `tests/test_axdata_mapping.py` | 新增「向量化 == 逐行」等价性用例 + 非 lot 单位拒绝用例 |

**未改**：落盘表（仍是 `kline_minute_live` / `kline_etf_minute_live`）、写入函数、
ETF 日K/enriched 聚合链路、读取端 canonical 优先 + live 补缺语义。

### 43.3 验证（2026-11-10 实测）

| 项 | 结果 |
| :--- | :--- |
| 股票取数 | 5891 只 → 5212 只命中 / 1,255,287 行 / **≈25s** |
| ETF 取数 | 2250 只 → 2040 只命中 / 475,224 行 / **≈10s** |
| 端到端（含落盘+聚合） | **≈52s**（旧 gtimg 路径 4~5 分钟） |
| 数据量一致性 | 与切换前逐位相同（1,255,287 行 / 5212 只） |
| 逐位一致性 | 11-09、6 只、1205 根重叠 bar：close/volume/amount max_rel = 0.000000 |
| 读取端 | `GET /api/kline/minute?symbol=600519.SH&date=2026-11-10` → 241 根、`source=axdata`、收盘 15:00；ETF 两只同样 241 根 |
| 真实 tick | 15:31 一轮：axdata 1,186,222 行 + gtimg 补 70,029 行 |
| 测试 | `test_axdata_client/mapping/provider_*` + `intraday_persist_etf` + `etf_daily_aggregate` + `minute_refresh` + `openapi_contract` + `layering` = **192 passed** |

### 43.4 踩到的两个坑（都已固化为测试）

| # | 坑 | 后果 | 现在 |
| :--- | :--- | :--- | :--- |
| 1 | **`limit` 省略字段** | 源端 Pydantic 是 `limit: int \| None = 1000`，省略等于吃默认 1000 行。首版写成「不写 limit 键」，端到端只拿到 14,762 行（每股 2.7 根），**表面成功** | 显式传 `100000`，并用 `count >= limit` 判截断，触顶整块回落 gtimg |
| 2 | **`vol_unit` 全局标志** | 向量化首版用「本批是否存在 lot」决定整批 volume，导致 `vol_unit` 为空的行被填上 volume | 改按行 `when/otherwise`；新增等价性用例当场抓到 |

块大小由行数上限倒推：300 只 × 242 根 = 72,600 行，相对 10 万留 27% 余量；
400 只/块到 96,800 行，上游多一根就会触顶。

### 43.5 回滚

改偏好 `intraday_minute_source` 为 `gtimg` 即恢复旧行为，**无需改代码、无需重启**
（每轮读取）。彻底移除则 `git revert` 本次提交 —— `_fetch_gtimg_rows` 全程保留。

### 43.6 已知风险

- **新鲜度耦合**：`minute_live` 由 AxData 自己 300s 采集，TSP 300s 读取，最坏滞后
  5~10 分钟（实测两端基本同步）。要更高频需先调 AxData `MINUTE_SOURCE_INTERVAL_SECONDS`。
- **单点依赖**：AxData 不可用 → 整轮回落 gtimg（4~5 分钟/轮），不丢数据。
- **AxData 重启会打断取数**：单块 ConnectError 只回落该块；若整轮期间服务重启，
  失败块会走 gtimg，日志 `axdata minute_live 块失败 (N 只), 回落 gtimg`。
- **`minute_live` 只有 2 天**（首日 11-09），只能替代当日写入，不能替代历史回补。
- **文件形态**：日内 241 个分钟分片，盘后合并成 `part-0.parquet`；读取端 glob 整个
  分区目录，两种形态都能读，无需分支。

详见 [`intraday-minute-source-axdata-2026-11-10.md`](intraday-minute-source-axdata-2026-11-10.md)。

## §44 日K扩展字段写入方切到 AxData `daily`（2026-11-10）

### 44.1 为什么改

`kline_daily_ext` / `kline_etf_daily_ext` 原来由 `lgdb_daily_ext_backfill`
**逐标的**请求 LGDB `日k:{code}:{ymd}`，一个交易日约 7.6k 次请求，且完全依赖
NAS 的 LGDB 读服务。AxData 侧已把同样的扩展列落进 `daily` 宽表，按日窗口
一次查询即可取全 —— 停 LGDB 直连前必须先换掉这个写入方。

### 44.2 改了什么

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/axdata_daily_ext.py` | 新增：`rows_to_ext()` 做代码/日期归一并套 ext 契约；`export_day()` 按日查询 AxData `daily`、按维表分流成股票/ETF 两张分区。复用 `lgdb_daily_ext_backfill` 的 `SCHEMA` / `classify` / `write_partition`，保证列序、类型、去重语义完全一致。 |
| `backend/app/jobs/daily_pipeline.py` | Step 2.4 按偏好 `daily_ext_source` 分派：`axdata`（默认）/ `lgdb`（回滚）。仍**不进 `stage_errors`**。 |
| `backend/app/services/preferences.py` | 新增 `DAILY_EXT_SOURCES`、`get_daily_ext_source()`、`set_realtime_monitor_config` 分支（非法值拒绝写入）。 |
| `backend/app/api/settings.py` | `GET /preferences` 与 `RealtimeMonitorConfigIn` 增加 `daily_ext_source`。 |
| `backend/tests/test_axdata_daily_ext.py` | 8 条：契约形状、丢弃无代码/日期行、**丢弃只有估值无 OHLCV 的行**、股票/ETF 分流、ETF `pb=0.0` 占位、幂等、空源不建分区、**维表全空时拒绝写入**。 |
| `backend/tests/test_daily_ext_source_pref.py` | 3 条：默认 `axdata`、`lgdb` 可回滚、非法值不落盘。 |
| `backend/tests/test_ext_backfill_pipeline.py` | 新增 1 条源码断言：必须用 `repo.store.data_dir`，禁止 `repo.data_dir`。 |

### 44.3 口径与验证（2026-11-09 / 11-10 实测）

| 项 | 结果 |
| :--- | :--- |
| 股票 ext 2026-11-09 | 5,522/5,522 行键完全重合；`pre_close`/`ref_close`/`turnover`/`pct_chg`/`amplitude`/`vol_ratio`/`total_share`/`float_share`/`total_mv`/`float_mv`/`pe_ttm`/`pb`/`volume_hand` **13 列 0 差异**，`is_st` 0 差异 |
| ETF ext 2026-11-09 | 2,066/2,066 行键完全重合；同上 13 列 0 差异；schema 完全相同 |
| 股票 ext 2026-11-10 | 5,572 行，与 `kline_daily_live` 键完全重合 |
| ETF ext 2026-11-10 | 2,138 行；比 ETF 日K少 54 只，均为 TSP `gtimg_agg` 聚合、AxData `daily` 尚无记录的品种（11-09 同类缺口 109 只，属既有覆盖差异，非本次引入） |
| 测试 | `test_axdata_daily_ext` + `test_daily_ext_source_pref` = 10 passed；ext/管道/契约相关 23 passed |

ETF ext 另有 2 只（`164606.SZ` / `164902.SZ`）不在 ETF 日K里。**它们不是退市
标的** —— 11-10 仍有正常成交（`vol=3` / `vol=26`，`amount` 与
`close × vol × 100` 相符）。真实原因是 TSP 的 `instruments_etf` 维表漏了它们，
而 `classify()` 对「两张维表都没有」的代码兜底成 `etf`，于是 ext 有、日K没有。
根因与修复见 §45。

### 44.4 三个必须记住的口径

1. **`pre_close` 语义**：AxData `daily.pre_close` 就是 TSP ext 的「原始昨收」，
   不是 `mapping.py` 里给 canonical 日K用的「除权参考价」。`ref_close` 单独取
   AxData 的 `ref_close`，实测与 LGDB 反推值逐位一致。
2. **`volume_hand`**：AxData `vol` 已是手，`round(0)` 后与 LGDB 的
   `round(股/100)` 同形；2026-11-09 5,522 行 0 差异。
3. **幽灵行**：AxData `daily` 会混入「只有 fuyao 估值、没有 OHLCV」的行
   （2026-11-10 实测 7 只）。ext 是日K侧表，必须按 `close` + `vol` 非空过滤，
   否则两表键不重合，LEFT JOIN 会出现「有估值没K线」的行。

### 44.5 回滚

偏好 `daily_ext_source` 设为 `lgdb` 即恢复旧路径，**无需改代码**；下一次
19:00 管道生效。彻底移除则 `git revert` 本提交 —— `lgdb_daily_ext_backfill`
一行未改。

### 44.6 上线时踩到的坑：`repo.data_dir` 不存在

首版在管道里写 `export_day(today, data_dir=repo.data_dir)`。`data_dir` 在
`DataStore` 上（`repo.store.data_dir`），`KlineRepository` 没有这个属性 ——
抛 `AttributeError` 后被 Step 2.4 自己的 `except Exception` 吞成
「日K扩展字段跳过」，**管道照常成功、日志只有一条 WARNING、实际一行没写**。

这正是「扩展字段失败不阻断管道」这条既定设计的副作用：它保护了看盘主链路，
同时也会把编码错误伪装成「上游没数据」。现在由
`test_ext_backfill_pipeline.py::test_axdata_ext_uses_store_data_dir` 做源码断言
拦住 —— 集成测试里 repo 是假对象，这类错误照样能通过。

### 44.7 第二个坑：维表缺失会把整市场股票写进 ETF ext

`lgdb_daily_ext_backfill.classify()` 对两张维表都没有的标的**兜底返回 `"etf"`**
（历史遗留：已退市 LOF 要进 ETF ext）。这对逐标的回补是合理的，但 AxData 路径
是整市场一次写入 —— 一旦 `instruments` / `instruments_etf` 当天同步失败，
5,500+ 只股票会整体落进 `kline_etf_daily_ext`，**分区看起来完全正常**。

现在 `export_day()` 在分流前检查：两张维表都为空 → 记 WARNING 并整日不写。
宁可缺一天，也不产生需要事后拆表才能修的污染。测试
`test_export_day_refuses_when_both_dimensions_missing` 钉住。

## §45 ETF 维表补回基金码段的第三路来源：AxData 维表（2026-11-10）

### 45.1 问题

`kline_etf_daily_ext` 里有 2 只（`164606.SZ` / `164902.SZ`）在 `kline_etf_daily`
里查不到，表现为「有 ext、无日K」。排查结论：**不是退市**，11-10 仍有正常成交。

根因是 `instruments_etf` 维表漏了它们，而补回机制存在**自锁**：

```
不在维表 → 不在 _fund_symbols_from_repo() 的补回名单
         → 每次上游整表覆写后仍不在维表
```

`_fund_symbols_from_repo()` 原本只扫两处：

1. 现有 `instruments_etf` 维表（`164606/164902` 不在）
2. `kline_etf_daily` 最近 60 个分区（这两只**从未**落过盘，全量 5000+ 分区 0 次）

两处都为空，于是永远补不回来。

### 45.2 改法

新增第三路来源 `_fund_symbols_from_axdata()`：查 AxData
`stock_basic_exchange`，按以下条件筛选后返回 `{symbol: name}`。

| 条件 | 原因 |
| :--- | :--- |
| `asset_type in (etf, fund)` | AxData 把 LOF 标成 `fund`，纯 ETF 标 `etf` |
| `listing_status == "listed"` | 排掉 17 只已退市 |
| `name` 非空 | **关键**：AxData 里「无名称」与「近 3 个月无成交」完全重合（59/59），是停牌/终止的壳记录 |
| 前缀 ∈ `_FUND_SYMBOL_PREFIXES` | 只补上游 ETF 列表不返回的基金码段；纯 ETF 由上游负责 |

过滤效果（2026-11-10 实测）：基金码段候选 563 只 → 487 只通过 → 与 TSP 维表
差集恰好 **3 只**（`160621.SZ` / `164606.SZ` / `164902.SZ`），不误纳 59 只死标的。
查询耗时 0.24s。

名称优先级：**现有维表（人工校对的中文名）> AxData 维表 > LGDB > symbol 兜底**。
AxData 已有名称时不再打 LGDB，省掉一次逐只请求。

### 45.3 验证（2026-11-10 实测）

| 项 | 结果 |
| :--- | :--- |
| `_fund_symbols_from_axdata()` | 487 只 / 0.24s，精确命中 3 只缺口，不含死标的与纯 ETF |
| `sync_etf_instruments()` | 维表 2250 → **2253**（+3），3 只均 `asset_type=etf`、`status=listed`、`is_tradable=true` |
| 日K回补 | 25 行写入；`kline_etf_daily` 已有这 3 只 |
| 键集校验 | 11-10 `kline_etf_daily_ext` 的 ext-only **从 2 降到 0** |
| 测试 | `test_etf_instruments_preserve_fund` 11 passed（原 6 + 新增 5） |

### 45.4 失败行为

AxData 不可用时 `_fund_symbols_from_axdata()` 返回 `{}` 并记 WARNING，
**退化为原来的两路来源**，不阻断维表同步。这是刻意的：维表同步失败会让
`resolve_asset_type` 大面积误判，代价远高于少补几只基金。

### 45.5 两个已知现象（非缺陷）

- **54 只 ETF ext 比日K少**：是新上市 ETF（`158xxx` 等），TSP 盘中 `gtimg_agg`
  先聚合出日K，AxData `daily` 次日才入库。11-09 的 canonical 里这 54 只全在，
  属源覆盖时序差，一天后自动补齐。
- **`check_amount_scale` 假警报**：用 3 只极小成交额标的（`amount` 仅 370/2963 元）
  做回补时，`median(amount/(close*volume*100))` 被拉成 0，触发
  「成交额量级异常」ERROR。逐只核对 `amount` 与 `close × vol × 100` 相符，
  数据本身正确，是该判据在小样本下不适用。

## §46 净值 / 个股资金流消费端切到 AxData（2026-11-10）

### 46.1 为什么改

`kline_daily_ext` 的**写入方**切完后，S10 溢价页和个股资金流面板仍在打 LGDB
（`基金净值` 表 / 桥 `/moneyflow`）。这两处是停 LGDB 直连的前置项，且读路径
本身简单（每只取最新 / 单股取尾部 N 行），适合先切、先观察。

### 46.2 改了什么

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/axdata_fund_nav.py` | 新增：读 AxData `fund_nav`，每只 code 取最新一条。日期归一 `YYYY-MM-DD`；`nav` 为空/非正的行不参与「最新」；`acc_nav` 显式置空（口径不同）。 |
| `backend/app/services/axdata_moneyflow.py` | 新增：读 AxData `moneyflow`，按裸码 `symbol` 过滤，为空再按 `instrument_id` 试；输出保持旧桥行形状并按日期升序取尾部 N 行。 |
| `backend/app/api/s10_premium.py` | `_load_navs()` 按偏好 `fund_nav_source` 分派：`axdata`（默认）→ `local` → `lgdb` 逐级回退。 |
| `backend/app/api/moneyflow.py` | 默认读 AxData，失败/为空回退 LGDB 桥；响应新增 `source` 字段。 |
| `backend/app/services/preferences.py` | 新增 `FUND_NAV_SOURCES` / `MONEYFLOW_SOURCES` 及 getter、`set_realtime_monitor_config` 分支（非法值拒绝写入）。 |
| `backend/app/api/settings.py` | `GET /preferences` 与 `RealtimeMonitorConfigIn` 增加 `fund_nav_source` / `moneyflow_source`。 |
| `frontend/src/pages/S10Premium.tsx` | 文案：净值来源改为 AxData。 |
| `frontend/src/components/MoneyflowPanel.tsx` | 文案：资金流来源改为 AxData。 |
| `backend/tests/test_axdata_fund_nav.py` | 8 条：日期归一、每只取最新、空/非正净值不覆盖、`acc_nav` 不透传、代码过滤、外部 client 不关闭。 |
| `backend/tests/test_fund_nav_source_pref.py` | 7 条：偏好默认/回滚/非法值 + `_load_navs()` 四级回退顺序。 |
| `backend/tests/test_axdata_moneyflow.py` | 4 条：日期映射、尾部截断、`instrument_id` 兜底、旧桥行形状。 |

### 46.3 口径与验证（2026-11-10 实测）

| 项 | 结果 |
| :--- | :--- |
| AxData `fund_nav` 落盘 | 10 只 / 236 行（20261008–20261110），`data/core/fund_nav.parquet` |
| S10 净值读取 | 10 只全部有值；境内到 11-10、跨境/LOF 停在 11-09（T+1 正常），`src=axdata:eastmoney` |
| AxData `moneyflow` 落盘 | `600519` 5 行（20261104–20261110），`data/core/moneyflow.parquet` |
| TSP 资金流读取 | `600519.SH` 5 行，字段与旧桥同形（`date` 横线格式、金额元） |
| 测试 | 新增 19 条 + 既有 axdata/ext 用例 = 30 passed；`s10/moneyflow/axdata` 相关 200 passed |

### 46.4 两个必须记住的口径

1. **`acc_nav` 同名不同义**：AxData `fund_nav.acc_nav` 是**累计净值（元）**，
   TSP 本地表 `acc_nav` 是**累计净值涨幅（%）**。读取侧显式置空，不透传；
   若以后页面要用累计净值，必须新增字段名而不是复用 `acc_nav`。
2. **日期形态**：AxData 查询层统一返回 `YYYYMMDD`，而 `_pick_nav()` 用
   `date.fromisoformat()` 判新鲜度。不归一成 `YYYY-MM-DD` 会让**每只标的**都被
   判成「净值日期已过期」，表现为整页 `status=stale`。

### 46.5 回滚

偏好 `fund_nav_source=local` 或 `lgdb`、`moneyflow_source=lgdb` 即恢复旧路径，
**无需改代码、无需重启**（`fund_nav` 有 600s 进程内缓存，最迟 10 分钟生效）。

## §47 休市日被误判成缺失交易日：候选日不再由跨资产分区反推（2026-11-10）

### 47.1 现象

2026-11-10 的盘后管道连续失败，界面报
「股票日K在 2026-05-04 有未完成修补或重算, 请到 数据→自检/修补 完成后再计算」。
`daily_pipeline` 每次都先跑 Step 0 修补，修补对 `2026-05-04` 取数拿到空，
抛 `数据源未返回 2026-05-04 的修补日K ()`，管道以 `failed` 结束（作业
`68fc183058` / `26f693a676` / `8b358029a0` / `d946055766` 均为此）。

### 47.2 根因

`2026-05-04`、`05-05` 是 A 股劳动节休市日（本地 `trading_calendar/all.parquet`
里 04-30 之后直接是 05-06）。但 `kline_index_daily` 有这两天的分区，各 2 行
`000867.SH` / `000869.SH`（港股指数，港股当天开市）。

`scan_recent_integrity(deep=True)` 原先把「任一资产族存在的分区」并入候选日：

```python
candidates |= {d for d in known_days if window_start <= d < today}
```

`known_days` 是三张日K表分区的并集，于是港股指数把 05-04/05 变成了
股票/ETF 的「应有交易日」→ 判 `missing` → 写进 `daily_integrity_state.json` →
`assert_usable` 锁死全部计算。数据源永远不可能返回这两天，修补只能失败，
形成死循环。

### 47.3 修复

1. **候选日以日历为准**（`data_integrity.py`）
   有权威日历时，跨资产分区只在「该日确实是交易日」时才并入候选；
   日历之外的日期仍按原逻辑进 `unconfirmed` 报告，不冒充缺口。
   无日历时行为不变（仍用分区证明开市）。
2. **休市日状态自愈**（`daily_health.py`）
   `_save()` 写盘前丢弃落在日历休市日的条目，`prune_stale_state()` 也把它
   计入 `closed` 统计并清理。这样即使旧版本写进过错误条目，升级后也会自动
   消解，不必人工改 JSON。

### 47.4 数据处置（一次性）

- `scripts/ops/prune_integrity_state.py` dry-run 显示 4 条全部命中 `closed`
  （stock/etf × 05-04/05-05），`--apply` 后状态条目 `4 → 0`；
  备份 `data/user_data/daily_integrity_state.json.bak-20261110231922`。
- 30 天自检重跑：`status=observed / repairable=0 / report_only=5`
  （5 条均为 ETF 少品种观测，不阻断计算）。
- 365 天 deep 扫描：`missing` 为 0，5 月无任何问题。

### 47.5 验证

- 新增 `tests/test_data_integrity.py::test_closed_day_partition_in_other_asset_is_not_a_candidate`
  （港股指数休市日分区不得让股票/ETF 判 missing）与
  `tests/test_daily_health_state.py::test_state_entries_on_closed_days_are_dropped`
  （存量休市日条目自愈）。
- 受影响模块：`test_data_integrity` / `test_daily_health_state` /
  `test_integrity_symbol_repair` / `test_precise_daily_repair` / `test_known_gaps`
  共 110 项通过。
- 生产验证：`assert_usable(stock/etf/index)` 全部放行；服务重启后 `/health`
  `status=ok`；盘后管道 `7c1ab04bec` 通过 Step 0 修补并正常进入同步阶段。

### 47.6 未做

| 项 | 为什么不改 |
|---|---|
| 删除 `kline_index_daily` 的 05-04/05 分区 | 港股指数当天确有行情，删除等于丢真实数据；问题在判定口径，不在数据 |
| 把港股指数从指数族剔除 | 属数据源/维表范围调整，与本次故障无关，需单独评估 |


## §48 盘后管道可用性整治：ETF 起点、状态登记、熔断与告警口径（2026-11-11）

### 48.1 现象（都是同一晚被看见的）

2026-11-10 19:00 的管道跑到 20:09，**69 分钟**；随后 20:00~07:00 的补跑
**10 轮全部判「未就绪」**，每轮又真跑一整条管道（单轮 75 分钟）。次日 08:00 的
告警推的是「**2026-11-11** 管道完全没有运行记录；ETF 日K (2026-11-11 分区不存在)」——
而真正没到的数据是 **11-10** 的，11-11 当时还没收盘。

四个独立缺陷叠在一起，任何一个都会让那一晚白烧：

| # | 缺陷 | 实测证据 |
| --- | --- | --- |
| a | ETF 日K起点恒等于 2004 | 69 分钟里 **57m46s（83%）** 是 ETF 日K回填：182 个取数窗口、2,492,576 行，单批 20–24 秒；5,457 个 ETF 分区的 mtime 每晚被刷一遍（同期 `kline_daily` 只有 1–2 个分区在动） |
| b | 就绪判定把「盘上有数据」读成「没有」 | 数据 23:23 已落盘，但落在 `part-stream-0.parquet`，`pipeline_state` 拼死读 `part.parquet` → 0 行 → `core_ready=False` |
| c | 未就绪没有任何止损 | 10 轮里既有抛 `PipelineStageError` 的，也有**跑完、不抛、只是数据不全**的；日志每小时一行 `ERROR scheduled daily_pipeline failed`，没有任何机制在看这个信号 |
| d | 08:00 告警报错日子 | 见上；看告警的人会去查一件当天还没发生的事，根因（11-10）反而没被提到 |

### 48.2 改法

**48.2.1 ETF 日K起点改为「缺口续传」（`_etf_daily_sync_start`）**

旧写法 `min(earliest_point, today-365)` 里 `earliest_point` 是库里最早的分区
（2004-03-22），于是「历史不足 1 年则回补」这条判断**永远走不到它想走的那一支**，
起点恒为 2004。新语义只有两条：

- 历史已够 1 年 → 从 `kline_etf_enriched` / `kline_etf_daily` 两张表里**更靠前的那个末日**
  往后补。`append_etf_daily` 是 merge 语义，与末日重叠是幂等的，顺带修掉末日的残缺行；
- 历史不足 1 年（新装/换库）→ 才回补到 1 年前；**完全空库**仍回补 3 年（二开保留，上游为 1 年）。

中间的历史空洞**不在这里扫** —— 那是完整性扫描（`etf_stale_day`）的职责。在这里顺手扫全历史，
就是每晚固定多烧 57 分钟。

**48.2.2 状态登记下沉进 `run_now`，并删掉 `on_result` 钩子**

`pipeline_state` 原先只在调度路径通过 `_run_tracked(on_result=...)` 登记，
于是 `/api/pipeline/run` 和 `repair_daily` 直接调 `run_now` 时**完全没有留痕**。
现在 `_record_state` 在 `run_now` 末尾自己调用，`state_day` / `trigger` 通过
`_run_tracked` 的 `**fn_kwargs` 一路透传（只在非 None 时下传，`_instruments_task`
这类只认 `on_progress` 的任务不受影响）。

`on_result` 是**删除**而不是保留：留一个「跑完再回调写状态」的入口，下一处调用方
迟早还会漏记。`_run_tracked` 的 docstring 里写明了这一点。

**48.2.3 连续未就绪熔断（`RETRY_MAX_CONSECUTIVE_FAILURES = 3`）**

同一交易日连续 3 轮未就绪 → 停止自动补跑，并通过 wb 推一次告警。3 轮足够区分
「源端数据晚了」（通常 1–2 轮自愈）和「管道坏了」。告警标记写在状态文件
（`retry_escalated_at`）而不是进程内变量 —— 服务重启后仍记得今天已经报过。

判据用 `core_ready` 而不是「有没有抛异常」：11-10 的 10 轮里多数是跑完、不抛、
只是数据不全，对下游来说结果一样。

**48.2.4 08:00 告警报「最近一个未就绪的交易日」（`last_unready_trading_day`）**

从 `today` 的**上一交易日**往回找，最多看 10 个交易日。`today` 本身不参与判定：
它的管道要到当天盘后才会跑，早上没有状态是正常形态，不是「未就绪」。
更早的日子即使缺数也已过处置窗口，每天重复报旧账会让告警失去信噪比。

**48.2.5 历史缺口修补后置 + 尽力而为**

`repair_known_data` 从 `run_now` 最前面（无 try 包裹）移到**当日日K同步之后**，并包在
try 里：失败只 `WARN` + 计入 `result["repair_failures"]`，**不进 `stage_errors`**
（进了就会在管道末尾抛 `PipelineStageError` → job 标 failed，又变成「历史缺口让今天显示失败」）。
`JobCancelledError` 不吞，取消语义照常。

这是 §47 的纵深防御：§47 修的是那次的具体根因（休市日被跨资产分区反推成候选缺口），
本条保证**下一次**任何修补失败都不会把当日数据一起拖下去。

### 48.3 关键取舍：分区命名问题在**读侧**修，不动 `kline_sync.py`

`part-stream-{i}.parquet` 这个首写命名是上游写入路径的既有行为。最直接的做法是
把 `kline_sync.py` 的写入改成 `part.parquet`，但 **`kline_sync.py` 恰好是自 baseline
（`78def8bc`，v0.3.34）以来上游唯一改过的后端文件**（上游新增
`from app.parquet import scan_daily_parquet`，把 `pl.scan_parquet(existing)` 换掉）。
在它上面加改动，等于把「升级时唯一的一处冲突」从 1 个变成 2 个，且新冲突落在写路径上。

所以改读侧，全部落在本地独占模块里：

- `pipeline_state.py` 三处读点（`enriched_rows_for` / `close_basis_ratio` / `etf_coverage`）
  改为 glob `part*.parquet`；
- `tickflow/repository.py::partition_parquets` 本来就 glob `part*.parquet`（本地新增，
  上游 0 处），`indicators/pipeline.py` 按 `date=*` 目录扫 —— 主链路已容忍两种命名。

**残余风险（明确记录）**：`app/` 下仍有约 151 处拼死 `part.parquet` 的读点，
集中在 `services/ext_data.py`、`tickflow/repository.py`、`api/ext_data.py`。
但 enriched 分区由 `indicators/pipeline.py` 写成 `part.parquet`，首写流命名的风险实际
只集中在 `kline_daily` / `kline_etf_daily`，而这两张表的主读点已容忍两种命名。
真要彻底消除，应在上游接受「写入恒为 `part.parquet`」之后随版本升上来，而不是在这里打补丁。

### 48.4 验证

- `test_etf_daily_sync_start.py`（6 条）：历史够 1 年续传、两张表末日取更早、
  历史不足回补 1 年、空库 3 年、`kline_etf_daily` 目录缺失时不得退回 2004。
- `test_pipeline_state.py`：熔断计数（尾部连续段，中间成功一次即清零）、
  一次性告警（重启不重推）、`last_unready_trading_day` 不含今天、周末跳过、
  只有 `part-stream-*.parquet` 的分区也要读到行数。
- `test_daily_pipeline_retry_target.py`：cron（0 参）与补跑（1 参）两种调用形态，
  以及 `state_day` / `trigger` 一路透传到 `record_attempt`。
- 影响面回归：`test_pipeline_state` / `test_daily_pipeline_retry_target` /
  `test_known_gaps` / `test_mining_schedule` / `test_pipeline_capacity` /
  `test_daily_health_state` / `test_data_integrity` / `test_etf_daily_sync_start`
  共 144 项通过；`test_partition_stream_naming` / `test_daily_partition_quote_ts` /
  `test_enriched_partial_partition` / `test_integrity_self_check` 共 55 项通过。

### 48.5 未做

| 项 | 为什么不改 |
|---|---|
| 改 `kline_sync.py` 写入名为 `part.parquet` | 上游唯一改动文件，见 48.3；代价是把升级冲突从 1 处变成 2 处，收益可由读侧等价取得 |
| 把 ETF 覆盖并进 `core_ready` | 会让重试整夜重跑整条管道（`pipeline_state.etf_coverage` 的 docstring 记了这条）；现在只单独报，由 08:00 告警说出 |
| 熔断后自动降级为「只补关键表」 | 缺一张表是不是「可接受」是业务判断，不该由调度器替人决定；停手 + 报一次更诚实 |

## §49 文档治理：过期归档、清单补登记、ext 侧缺口实测（2026-11-12）

本轮不改业务代码，只做三件事：把**说错的**改对、把**结束的**归档、把**漏登记的**补上。
记在这里是因为其中两项会影响升级复核的判断。

### 49.1 归档

23 份已结束的施工文档移入 [`docs/archive/`](archive/README.md)（一次性交接、当次审核报告、
专项待办、历史盘点）。`archive/README.md` 逐份写了「是什么 / 为什么归档」。
留在 `docs/` 根的是活文档（`data-structure.md`、`data-dictionary.md`、`upgrade-manifest.yaml`、
`known-gaps.yaml`、本台账）与设计文档（`axdata-integration-design.md` 等）。

被代码注释按**章节号**引用的两份（`data-remediation-plan-2026-11-05.md` 的 `R3`/`§8.1`/`§8.2`、
`data-architecture-todo-2026-11-07.md` 的 `D16`）是**归档而不是删除**，4 处注释路径已同步改到
`docs/archive/`。归档后全仓 Markdown 链接 0 断链。

### 49.2 升级面清单补登记 6 个隐性分叉

`scripts/ops/upgrade_surface.py` 之前一直报 6 个 `[FAIL] 官方文件被修改但未登记`：
`data_providers/minute_normalizer.py`、`factors/ext_factors.py`、`services/minute_gaps.py`、
`services/mining_preflight.py`、`services/screener.py`、`services/screener_work.py`。
现在全部登记进 `core_patches`（72 条），脚本输出 `OK: 所有官方文件改动都已登记`。

同时修了脚本自身一个错误语义：它把「`HEAD` != 清单 `baseline`」报成 WARN，但 baseline 是
**上次落地的上游 tag**，本地二开提交本来就在它后面（当前 133 个）。改成只在
「baseline 不在 `HEAD` 祖先链上」时才 WARN —— 那才说明清单基线写错了或换了分支。

`upgrade-playbook.md` 的「基线」一段此前还写着 `v0.3.33` / `4f63c6cc`（v0.3.34 升级前的旧值），已改。

### 49.3 ext 侧缺口：三处实测（改的是文档，缺陷仍在）

治理 ETF 缺口文档时核对数字，发现「日K 补完了」被当成了「补完了」：

| # | 事实 | 性质 |
|---|---|---|
| N-1 | `kline_etf_daily_ext` 缺 508/180 **1,858 行 / 23 天**；存在的 2,098 行 `pre_close`/`pct_chg` 零 NULL | 补数流程漏一步：`export_day` 只从 axdata `daily` 取数，而 LGDB 断供的那 80 只在 axdata 里也没有 |
| N-2 | 2026-10-22 / 10-23 / 11-02 **两张 ext 表都没有分区**，日K 有 7,738 / 7,742 / 7,748 行 | `data_health._common_day(daily, ext)` 会退回上一个有 ext 的日子，**健康检查看不见** |
| N-3 | 2026-11-11 `kline_etf_daily_ext` 有 76 行 `axdata:tdx`，`kline_etf_daily` 无对应日K | 写侧缺「与日K键重合」守卫；ETF 健康检查因此 `status=red` |

三处均**未修**，只把事实写进 `docs/etf-daily-gap-todo-2026-11-10.md`（T6.1~T6.3）与
`docs/etf-gap-execution-plan-2026-11-10.md`（新增 7.1 节），并把 `known-gaps.yaml` 的
`etf-ext-fund-classes-2026-11-05` 从「字段持续返回空」改成按 `(symbol,date)` 键重测的准确描述。

另外 ext 表有**三代 schema**（13 / 16 / 17 列，2026-10-26 与 10-29 各变一次），
跨分区读必须 `union_by_name=true`，否则在 2026-10-26 之前的分区上读 `turnover` 直接抛
`BinderException`。

## 50. 阶段 0 收尾：0-3 `bps` 真做除法（2026-11-12）

### 50.1 缺陷

`app/plugins/axdata/provider.py::_derive_bps` 的函数名与 docstring 都写
「`bps = 最新价 / pb_mrq`」，实现却直接 `return {symbol: norm_amount(pb_mrq)}` ——
**没做除法，而且用了成交额口径的 `norm_amount` 去归一一个无量纲倍数**。

下游 `backtest/fundamentals.py:32` 定义 `"pb_latest": {"column": "bps", "price_ratio": True}`
（因子值 = `close / bps`）。代入 `bps = pb` 得 `close / pb`，量纲是「元」而不是「倍」，
横截面排序被股价主导。对照 fuyao 的真实现（`plugins/fuyao/provider.py:1208`）确实是两份快照相除。

第二个缺陷叠加：`symbols[:100]` 只取前 100 只，而全市场约 5,892 只 —— 即使除法修好，
覆盖率也只有 1.7%。

**为什么 11-11 的审计没能在盘上抓到它**：`data/financials/metrics/part.parquet` 的 mtime 是
11-09 23:45，而六项路由切到 axdata 是 11-09 23:57（`secondary-development-changelog` §39.3）。
盘上那份 `bps` 还是 fuyao 写的正确值（中位数 5.83 元，`close/bps` 中位数 2.49），
所以按数据反查会得出「看起来是对的」的结论。**缺陷是潜伏的**：下一次 `sync_metrics`
就会把 `pb_mrq` 写进去。这也说明「按落盘数据验收」不足以发现这类缺陷，必须有生产方单测。

### 50.2 改法

`mapping.py` 新增 `derive_bps(pb_mrq, last_price)`：`price / pb`，任一侧缺失/非正数返回
`None`（不造 0，不造 inf）。放在 mapping 层而不是 provider 里，是为了让「口径换算点」唯一、
可测 —— 与 `norm_amount` / `norm_pct` 同一条约定。

`_derive_bps` 改为取两份快照：`stock_valuations_fuyao` 给 `pb_mrq`，`tencent_realtime_snapshot`
给 `last_price`，按 `_VALUATION_BATCH = 100` 分批（源端硬上限），并加 `FIN_INTERVAL_S` 节流
（全市场 ≈ 118 个请求，旧实现只有 1 个）。单批失败只丢该批，不抛错。

### 50.3 验证

新增 `backend/tests/test_axdata_bps.py`（9 条）：除法正确（`pb=2.0, price=20.0 → bps=10.0`）、
茅台量级交叉验证（`5.8017 / 1258.62 → 216.94`，并断言 `>100` 以挡住「碰巧差一个数量级」）、
超 100 码分批（250 只 → 6 次请求，无超限批次）、缺一侧留空、`pb<=0` 拒绝、单接口失败不抛错。

**反向检查**：把实现回退成旧版后 9 条里 6 条转红，恢复新版全绿 —— 说明这些断言确实咬住了缺陷，
不是摆设。

`upgrade_surface.py` 仍 `OK`：`plugins/axdata/*` 是本地新增文件，不占官方改动额度。

### 50.4 仍待办

`pb_latest` 的正确性还依赖 `bps` 的**时效对齐**：`metrics` 按报告期（季报）落盘，而
`derive_bps` 用的是「当前」快照。同一只股票在两次财报之间重新同步，`bps` 会随股价漂移。
本次没动这个语义（fuyao 那份实现也一样），但它是 `pb_latest` 残差的主要来源，
记在此处以免误以为 0-3 修完就等于因子正确。

---

## 51. 阶段 0 收尾：0-5 `adj_factor_etf` 三写者收敛为单一实现（2026-11-12）

### 51.1 缺陷：不是两个写者，是三个

审核 P0-4 记的是「两个写者、去重方向相反」。实测是**三个**，而且第三个才是真正
把盘上数据写坏的那个：

| 写者 | 列数 | 去重 | 触发 | 状态 |
| :--- | ---: | :--- | :--- | :--- |
| `kline_sync._merge_adj_factor_store` | 8（规范 3 + 明细 5） | `keep="last"` | 每日 19:00 流水线 | 正常 |
| `services/etf_adj_factor_derive.main` | 4（规范 3 + `source`） | `keep="first"` | 手工 CLI | 可运行 |
| `scripts/trading/scripts/collect_etf_adj_factor.py` | **3** | `keep="first"` | launchd 19:45 | 11-07 起崩溃 |

第三个写者的合并是
`existing.select(["symbol","trade_date","ex_factor"])` + `keep="first"` ——
那个 `select` 就是窄化点：它先把存量的 5 个明细列和 `source` 丢掉，再写盘，
于是**一次落盘删掉整列**。盘上文件在 2026-11-06 19:46 变成 3 列正是这么来的，
`schema_audit` 至今报 `missing=['source'] order=drift`。

它还连续 4 天写盘失败（11-07 ~ 11-10）却没人知道：写盘前 `import
app.tickflow.repository` 取写者守卫，那条链要 `pydantic_settings`，而脚本跑在
trading venv（只有 requests + polars）→ 每天 `ModuleNotFoundError`，launchd 只记
`rc=1`；11-11 恰好 0 个事件提前 `return 0`，把故障掩盖成「今天没除权」。

**为什么三个写者能共存**：它们都传 `writer="etf_adj_factor_derive"`，都等于表
owner，`_assert_writer` 与 `assert_canonical_write_path` 自然全过。守卫校验的是
「writer 名与 owner 是否匹配」，不是「这张表有几个写入口」。

### 51.2 改法：一份实现，按来源排信任

新增 `backend/app/services/adj_factor_store.py`，只依赖 `polars` +
`schema_registry`（后者也只依赖 polars），所以 trading venv 也能导入。

去重不再由「谁最后跑」决定，改按 `source` 定信任序：

    provider(0) < derived_split(1) < derived / derived_lgdb(2) < legacy(3) < 未知(3)

高信任永远赢；同信任级才由 `prefer` 决定（provider 侧重跑取 `"new"`，推导侧补
缺口取 `"existing"`）。验收判据是**执行顺序交换后结果逐行相同**，已用真实数据
（267 行 provider + 36 行 derived）验证通过。

`align()` 只补列、不 `select` 掉调用方的列 —— 那正是原缺陷；`write()` 统一做
「读存量 → 合并 → 守卫 → 原子写」，原子写的临时名带随机后缀，两个进程并发写
同一文件不会交错。

三个写者全部改为调用它：derive 的 `merge_with_existing` 与 `main`、采集脚本的
合并与 `atomic_write`。采集脚本的写者守卫不再 import `app.tickflow.repository`，
改由 `adj_factor_store.assert_owner` 先比对 registry owner，能导入时再叠一层
repository 的权威守卫 —— 两条都过才写盘，且 trading venv 不再崩。

### 51.3 数据源只剩 axdata，这让 0-5 从「顺序问题」变成「无人生产」

用户指出：**除 axdata 外其他数据源均已弃用**。核实后 ETF 因子的四条生产路径：

| 路径 | 结果 |
| :--- | :--- |
| `kline_sync` + axdata | **空**。`get_adj_factors` 对 `asset_type != "stock"` 直接返回 `empty_adj_factor()`（事件源不含基金，实测 510050.SH 返 0 行） |
| 回退 TickFlow | 46/46 分块 `无除权因子查询权限`（2026-11-12 06:02 日志） |
| `collect_etf_adj_factor.py`（LGDB） | 11-07 起崩溃，且 LGDB 已弃用 |
| `etf_adj_factor_derive` | **可用**，读本地 axdata 落的 `kline_etf_daily` + `_ext`，但**从未被任何调度器引用** |

即：axdata-only 之后，ETF 除权因子**没有任何调度路径在生产**。盘上 267 行停在
2026-11-06，而 `kline_etf_daily_ext` 已到 11-11。

实测已造成错数（不是潜在风险）：derive 从 axdata 数据反推出 11-10 / 11-11 共 7 条
事件，其中 6 只的 enriched 前复权价**完全未调整**（`enriched/raw == 1.0`）：

| 标的 | 日期 | ex_factor | 影响 |
| :--- | :--- | ---: | ---: |
| 560020.SH | 2026-11-11 | 1.03512 | +3.51% |
| 560070.SH | 2026-11-11 | 1.029075 | +2.91% |
| 515450.SH | 2026-11-10 | 1.017123 | +1.71% |
| 159545.SZ | 2026-11-11 | 1.009281 | +0.93% |
| 520810.SH | 2026-11-11 | 1.00402 | +0.40% |
| 530880.SH | 2026-11-10 | 1.002804 | +0.28% |

`|ex_factor-1|>0.2%` 且 enriched 未调整的事件共 11 条（含 7 月的）。这些标的的
MA/MACD/BOLL 在事件日前后都有断层。

### 51.4 derive 现在是唯一生产者，补上重算与调度

`--apply` 原先只写因子表、不重算 enriched —— 写因子不重算等于没修（enriched
仍是旧口径）。现在 `--apply` **默认重算**受影响标的（`--no-recompute` 可关，
`--recompute-start` 可指定起点）。

**重算起点必须是标的的第一根K线，不是最早事件日**（`first_daily_date()`）。
这一条第一次实现时搞错了，真实数据上立刻暴露：前复权是
`adjusted = raw × cumprod_at_D / cumprod_total`，新增一个 D 日事件改变的是
**D 之前所有行**的比例（除以 ex_factor），D 当天及之后不变。只从事件日重算，
历史就被切成两段 —— 前段旧比例、后段新比例，除权日当天凭空多出一根
`ex_factor` 的假跳空。实测代价：560020.SH 2026-07-09 前复权价 1.051 → 0.9999
（-4.9%），而真实跌幅是 -1.5%；515450.SH 同日 -1.09% 被放大成 -2.76%。
现已按第一根K线重算，两个日期都回到与原始涨跌幅一致。

覆盖范围要如实记：derive 依赖 `kline_etf_daily_ext.pre_close`，该表只有
2014-01-15 起的 3109 个分区（日K 有 5457 个），所以历史段仍补不了 —— 这是既有的
`etf_adj_factor_partial` known-gap，本次未变。

### 51.5 验证

* 新增 `tests/test_adj_factor_store.py`（15 条）：顺序无关、窄写者不删列、
  未知来源最低信任、守卫拒绝非 owner 与匿名、结构扫描「除本模块外不得直写该表」；
* 新增 `tests/test_collect_etf_adj_factor_contract.py`（5 条）：脚本在无
  pydantic/httpx 环境下可导入（挡 11-07 那类回归）、3 列写盘后明细列仍在、
  provider 值优先、守卫仍生效；
* 负向对照：把 `atomic_write` 退回 `df.write_parquet` 后 3 条转红，把合并退回
  3 列 `select` 后 `derived_lgdb` 标记消失的断言转红；
* 真实数据端到端：`--apply --data-dir <副本>` 写入 303 行 / 223 只，9 列齐全
  （含明细 5 列与 `source`），36 行标记 `derived`；
* **enriched 全历史对拍**：对因子表里 223 只标的的 178,360 根K线，用独立的
  `cumprod/total` 计算逐行比对 `kline_etf_enriched.close`，最大相对误差 `0.0`，
  0 行不一致；无因子的 1,985 只标的 2,318,007 行，`enriched == raw` 无一例外
  （前复权只该动有事件的标的）；
* `upgrade_surface.py` 仍 `OK`（`adj_factor_store.py` 是新增本地模块，不涉及
  官方文件）。

### 51.6 仍待办

* **`collect_etf_adj_factor.py` 应当退役**：它依赖的 LGDB 已弃用，功能被 derive
  完全覆盖。本次只修了它的写坏数据与崩溃，没有删它 —— 删除前要确认
  `scripts/ops/etf_adj_factor_daily.sh` 的 launchd 任务已卸下，否则会出现
  「脚本没了但任务还在」。调度侧已经改好：`etf_adj_factor_daily.sh` 现在调
  derive，不再碰这个脚本。
* **derive 重算的耗时没有收敛**：`recompute_daily_symbols` 走
  `repo.daily_repair_files()`，无日期收窄，每次都要遍历 5,457 个 ETF 分区，
  34 只标的的全历史重算实测 54~74 秒。日常增量每天只有几只标的、事件都在
  近期，代价可接受；但**首次全量回补**（一旦补上 ext 历史分区）会是一次
  5,457 分区 × 2,200 只的重算，需要先做日期收窄再跑。
* 股票侧 `adj_factor` 已由 axdata 正常覆盖（57,944 行 / 5,453 只 / 到 11-12），
  不受本次影响。

## 52. 阶段 1：`backend/app/core_rules/` —— 契约从「靠复制传播」改为「一个权威 + 被测试钉住的副本」（2026-11-12）

### 52.1 根因

同一份口径在上游文件里有 4 份副本，改一处漏一处，且**漂移是静默的**：

* 分钟列清单：`minute_normalizer.CANONICAL_MINUTE_COLS`（8 列）、
  `kline_sync._MINUTE_CANONICAL_COLUMNS`（9 列）、`custom/provider.py._MINUTE_COLUMN_ORDER`、
  `axdata/mapping.MINUTE_OUT_COLS`。少一列 `source` 不报错 —— 归一函数末尾的
  `df.select(keep)` 把它裁掉，落盘层再补 null，2026-11-09 全分区 `source` 为空即此故。
* 日K 列清单：`normalizer.DAILY_COLS`、`kline_sync.CANONICAL_DAILY_COLS`、
  `mapping.DAILY_OUT_COLS` 三份，其中 `quote_ts` 在一份里有一份里没有。
* 单位口径：`mapping.norm_vol` 与 `minute_from_rows` 的向量化分支各写一份判定，
  向量化版本悄悄放宽了标量版本。
* 除权参考价 / 涨跌停：`price_limits.py`、`fuyao/provider.py`、`tdxquant/provider.py`
  各一份；tdxquant 那份的北交所判据是「裸码以 8/4/92 开头」而不是 `.BJ` 后缀。

### 52.2 为什么是「新建目录」而不是「删副本」

§6 硬约束：不动上游文件。副本大多落在上游文件里，删它们要付升级冲突的代价，
而钉住它们只需要一个测试文件。所以本阶段达成的是**一个权威 + 若干被测试钉住的
副本**，不是「物理上只有一份」。`core_rules` 无 `app.*` 依赖，插件可直接 import。

五个模块：`schema.py`（列清单与 dtype）、`units.py`（手/元/小数制）、
`ref_price.py`（两种「昨收」口径）、`price_limits.py`（幅度表/无涨跌幅窗口/half-up 取整）、
`__init__.py`（刻意不 eager import，避免「只想拿一个列清单却初始化 numpy」）。

### 52.3 关键判据（handoff §4.2）

删掉 `intraday_persist` 里下游补 `source` 的那几行之后，
`tests/test_minute_provider_stream.py` **仍然通过**：

```
assert published[0].columns == frame(["a"]).drop("amount").columns + ["source"]
assert published[0]["source"].to_list() == ["stream"]
```

说明 `source` 现在真的在 provider 出口（`mapping.minute_from_rows`）落成实体列，
而不是靠落盘层事后补 null。这条判据的价值就在这里：它区分「补列掩盖问题」与
「出口真的给对了」。

### 52.4 改动清单

新增（`new_modules`，零升级面）：
`backend/app/core_rules/{__init__,schema,units,ref_price,price_limits}.py`、
`backend/tests/test_contract_core_rules.py`（49 条）。

转发到权威（我方文件，零升级面）：
* `plugins/axdata/mapping.py` —— `DAILY_OUT_COLS`/`MINUTE_OUT_COLS`/`norm_vol`/`norm_pct`/
  `norm_amount`/`price_limit`/`ref_price`/`_to_float`/`_daily_schema`/`_minute_schema`
  全部转发；`minute_from_rows` 的 `with_columns` 增补 `source` 实体列；
  向量化单位校验改为对 `vol_unit` 去重值逐个调 `core_units.check_vol_unit`。
* `services/intraday_persist.py` —— 删除下游 `source` 补列。
* `plugins/tdxquant/provider.py`、`plugins/fuyao/provider.py` —— `_ref_price`/`_price_limit` 转发。

转发到权威（上游文件，已在 `core_patches`，未新增升级面）：
* `data_providers/minute_normalizer.py` —— `CANONICAL_MINUTE_COLS = list(core_schema.MINUTE_COLS)`。
* `services/kline_sync.py` —— `_MINUTE_CANONICAL_COLUMNS = core_schema.MINUTE_COLS`。

`app/price_limits.py` 与 `app/data_providers/normalizer.py` **一字未改**，
由测试钉住与 `core_rules` 逐值一致。

### 52.5 验证

* `tests/test_contract_core_rules.py` 49 条全绿，覆盖：四份日K/分钟K列清单互等、
  `MINUTE_COLS` 末列必须是 `source`、涨跌停幅度 × 5 板块 × 5 个制度日期 × ST
  的标量与向量化逐值一致、无涨跌幅窗口、`limit_price` 整数分 half-up
  （含「朴素 `round(p*(1+pct),2)` 会差一分」的反例）、除权参考价 half-up、
  单位白名单、`core_rules` 不得 import `app.*`、`__init__` 不得 eager import。
* 全量后端回归按分片跑完（单次命令有时长上限，xdist 并行会因临时目录竞争误报，
  故关键分组串行复核）。**改动引入的失败：0**。以下失败经 `git stash` 对照确认
  **改动前即失败**，与本次无关：
  `test_data_integrity_api.py`（2 条）、`test_data_layout_guard.py::test_no_year_partition_in_repo_data`、
  `test_ext_pages_import_source.py`（3 条）、`test_quote_demand.py` 的 teardown error、
  `test_symbol_data_concurrency.py::test_list_and_detail_share_daily_preparation...`、
  `test_tdxquant_probe.py`（3 条，`ModuleNotFoundError`）。
* `python3 scripts/ops/upgrade_surface.py` → `OK`（73 条 core_patches / 72 条 new_modules）。
  顺带补登记了长期遗漏的 `backend/app/plugins/tdxquant/provider.py`
  （v0.3.34 基线即有差异，此前未登记）。

### 52.6 仍待办

* **阶段 2**：读侧收敛 —— `app/` 下 43 个文件里 94 处 `"part.parquet"` 字面量
  改为 `repository.read_table()`，并加 CI 禁令。
* `custom/provider.py._MINUTE_COLUMN_ORDER` 是第四份分钟列清单，本阶段未动它
  （它在另一个上游文件的私有方法里）。阶段 2 一并收。

## 53. 方案 × 成果对照审核稿（2026-11-12）

### 53.1 为什么要单独出一份

用户要求「把方案和成果放一起」审核。方案散在三处（审核报告 §5 路线图 / §6 十二个
量化判据 / 本 handoff §4 未做清单），成果散在 6 个提交和盘上数据里，不并排就无法
判断「方向是否一致」。对照稿落在
[`review-2026-11-12-plan-vs-delivery.md`](review-2026-11-12-plan-vs-delivery.md)，
本节只记结论与写作过程中新发现的事实。

### 53.2 结论

十二个量化判据：**6 项达标**（连续失败上限、状态登记路径、known-gaps 上界、
插件导入 core_rules 数、管道耗时、状态与分区一致）、**2 项部分达标**（分钟列契约
版本数、`ref_price` 实现数）、**4 项未达标**（ETF 日K 晚入库是配置问题；字面量
150 行/52 文件与 `partition_parquets` 6 文件是阶段 2 未开工；WARN 8,361 是运维噪声）。

**没有一条未达标是「做错了」**，全部是「还没做」或「配置/运维」。方向一致。

### 53.3 写对照稿时新查实的三件事

**（a）股票侧 `adj_factor` 并没有停更 —— 早前的判断是错的。**
`data/adj_factor/all.parquet` 57,944 行 / 5,453 只，`trade_date` 最大 **2026-11-12**
（11-10 13 行、11-11 8 行、11-12 6 行，连续无洞）。`无除权因子查询权限` 与
`能力集变化: 7 → 2` 是 **TickFlow 回退路径**的报错（Free 档），axdata 主路径正常。
这条已在对照稿 §5.4 记为「被证伪的旧结论」，避免后续会话再当故障传。

**（b）11-12 夜间那 4 轮 `core_ready=false` 是修复前的代码跑的，不能用来判熔断失效。**
熔断提交 `56fe6de7` 的时间是 **07:35:03**，而 4 轮未就绪全部发生在 07:11 之前
（01:09 / 03:16 / 05:14 / 07:11）。07:35 之后至今只跑过一次 19:00（一次成功），
所以熔断目前是「单测达标、真实触发未观测」。

**（c）`kline_etf_daily` 缺 2026-11-12 分区，根因是 `preferences.json` 少一个键。**
盘上 `kline_etf_daily` 5457 个分区、末个 `date=2026-11-11`；`kline_etf_daily_ext`
已到 11-12（2,258 行）。19:00 日志只有指数分支（`index/etf daily synced: 1..6/6`），
ETF 分支整段无输出 —— `preferences.json` 只有 78 字节两个键，没有
`pipeline_pull_etf`，而 `get_pipeline_pull_etf()` 默认 `False`（`test_pipeline_pull_types.py`
把该默认值钉成契约）。同一晚 06:00 的 retry 跑过这段（2004→2026 全量回填，
07:11:41 结束），说明当时开关是开的。**文件在 18:25:53 被改成 78 字节的原因未查明**：
`save()` 是 merge-write 不会删键，18:25 前后无 settings 写入日志，也没有恢复出厂端点，
两份备份（`from-nas` 18 键 / `.bak-20261019` 16 键）都含 `pipeline_pull_etf: true`。
这是本轮唯一没有闭环的异常，已在对照稿 §5.1 单列。

### 53.4 与方案不一致的六处（都在对照稿 §4 说明了理由）

0-4 改读侧而非写侧；0-6 读失败返回 0 而非抛错；`ref_price` 物理上仍 3 处
（上游 `price_limits.py` 本轮零改动 + 回填脚本自带一份且无测试）；出口断言改为
测试期；阶段 1 目标收窄为「一个权威 + 被钉住的副本」；以及本轮自查修正的两处实质错误
（axdata `72466a8` 参考价公式、tsp `b3274fe5` stocksdk 缺 `source`）。

### 53.5 仍待办

* 阶段 2 未开工：150 行 `part.parquet` 字面量 / 52 文件 → `repository.read_table()` + CI 禁令。
* `data_providers/custom/provider.py:49` `_MINUTE_COLUMN_ORDER` 已登记
  `upgrade-manifest.yaml:171` 但**没有测试钉住**，是 6 份分钟列清单里唯一裸奔的一份。
* `scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` 无测试、未收敛。
* 人工处置一件：重启 AxData 服务后跑 `etf_adj_factor_daily.sh` 让 2,509 行 ETF 因子落地。
* ~~补回 `pipeline_pull_etf` 并查清 18:25 的改写~~ —— 已闭环，见 §54。

## 54. `preferences.json` 被改写：根因是测试污染，已加护栏（2026-11-12）

### 54.1 现象与代价

`data/user_data/preferences.json` 在 2026-11-12 18:25:53 变成 78 字节两个键，
`pipeline_pull_etf` 消失 ⇒ 当晚 19:00 的 `daily_pipeline.py:679` `if pull_etf:`
整段跳过 ⇒ `kline_etf_daily` 缺 2026-11-12 分区。这是对照稿 §5.1 里
**唯一没有闭环的异常**（当时判断「`save()` 是 merge-write 不会删键、18:25 无
settings 写入日志、无恢复出厂端点」）。

### 54.2 根因（已复现，四步）

1. `tests/test_quote_demand.py::test_partial_quotes_merge_both_raw_and_enriched_instead_of_replacing`
   第 120 行 `del service._process_full_market_records` 删的是 `market` fixture
   刚 patch 上去的**实例属性**，不是类方法；
2. 用例结束时 `monkeypatch.undo()` 逆序 `delattr(service, "_process_full_market_records")`
   抛 `AttributeError`，**undo 循环半途中断** —— 这也是该用例长期显示 ERROR 而非 FAILED 的原因；
3. 同一 fixture 第 19 行早先 patch 的 `preferences.load`
   （返回 `{"realtime_data_provider": "tickflow"}`）因此没被还原，**泄漏进后续测试文件**；
4. 同进程跑到 `test_quote_service_boot_check.py::test_logs_and_does_not_start_when_tier_disallows`
   （只 patch `get_realtime_quotes_enabled`、**没 patch `save`**）：档位 none ⇒
   `boot_check()` → `_save_enabled(False)` → 真实 `save()` → `current = load()`
   拿到泄漏的假字典 → 合并 `realtime_quotes_enabled: False` → 整体覆盖真实文件。
   **产出恰好 78 字节两个键。**

写盘瞬间的证据（`atomic_write_text` 探针）：`preferences.load` 的身份是
`<function market.<locals>.<lambda>>`，返回值 `{'realtime_data_provider': 'tickflow'}`。

**为什么之前查不出来**：这条路径不经过 HTTP、不经过 settings 端点、不写
`backend.log`，只留一个 `os.replace` 的 inode 变化 —— 与现场完全吻合。
而且泄漏依赖「同一次 pytest 进程里先跑 `test_quote_demand.py` 再跑 boot_check」，
单跑任一文件都不复现，所以前一轮用 26 个单文件 canary 测不出来。

### 54.3 处置

* **不改上游测试文件**（`test_quote_demand.py` 与 `test_quote_service_boot_check.py`
  都是基线 `78def8bc` 自带，按「不动上游」原则不动）。
* 新增本地 `backend/tests/conftest.py`（上游无此文件，零冲突面）：
  ① 把测试进程的 preferences 落盘目标重定向到临时目录，显式设了
  `DATA_DIR=tmp_path` 的用例仍走自己的隔离；② 逐用例校验真实文件指纹，
  被改写直接 FAIL；③ 逐用例还原 `load`/`save`/`atomic_write_text`，
  把泄漏影响面收敛到出事的那一个用例。

### 54.4 验证

* 护栏前：`pytest tests/test_quote_demand.py tests/test_quote_service_boot_check.py`
  ⇒ 真实文件变 78 字节（每次必现）。
* 护栏后：同一条命令文件保持 107 字节；466 个测试文件分 6 片跑完，
  真实 `preferences.json` 全程 107 字节未变。
* 副作用检查：把 conftest 临时移走后同一批用例的失败数完全一致（22 failed /
  108 passed），说明护栏没有掩盖既有失败，也没有引入新失败。

### 54.5 仍待办（上游修好后可删护栏的对应部分）

`test_quote_demand.py:120` 应改成 `monkeypatch.delattr(service, ...)` 或在 `market`
fixture 里用 `monkeypatch.setattr(service, "_process_full_market_records", ..., raising=False)`
的对称写法；`test_quote_service_boot_check.py` 的 `_make()` 应同时 patch
`preferences.save`。这两处是上游的，建议随下次上游升级反馈。

## 55. 阶段 2 完成：`part.parquet` 分区拼接读点清零（2026-11-12）

### 55.1 口径修正：不是 150 行，也不是 62 行

阶段 2 的目标原写作「把 `backend/app` 下 150 行 / 52 文件 `part.parquet` 字面量
降到 0」。实测后确认这个口径**会把正确的代码也判成违规**，必须先分桶：

| 类别 | 是什么 | 该不该改 |
| --- | --- | --- |
| **`date=` 分区拼接** | 自己拼 `.../f"date={d}"/"part.parquet"`，或 `glob("date=*/part.parquet")` | **必须改**。上游首写落 `part-stream-{i}.parquet`，这类写法会漏掉「刚写第一天」的分区（2026-11-09 事故根因） |
| 单文件表 | `financials/`、`ext_data/<id>/`、`fund_nav/`、`user_trades/`、`share_capital`、`regime_builder`、`market_mainline` | 不改。这些表没有 `date=` 分区，落盘名就叫 `part.parquet`，这是契约 |
| 写路径 | 往 `date=` 分区里**写** `part.parquet` | 不改。改成别的名字会破坏 `partition_parquets` 的合并语义 |

按这个口径重测：可迁移读点 **9 行 / 6 文件**（不是 51 处，也不是 62 行）。
数字差一个量级的原因是原来把单文件表和写路径一起数了。

### 55.2 CI 禁令改成按桶计数

`backend/tests/test_no_part_parquet_literals.py` 重写：

* 从「正则扫行」改成 **`ast` 解析**。命中判据是「同一表达式里既有 `date=` 又有
  `part.parquet`」，注释和文档串里的提及不再误判；
* 变量中转要还原（`for d in root.glob("date=*"): ... d / "part.parquet"`），
  按文件内赋值/循环变量展开，深度 3；
* 写路径用 `(文件, 函数名)` 精确白名单 `WRITE_PATHS`，并有
  `test_write_path_allowlist_is_still_accurate` 反向校验 —— 函数改名会让测试
  失败提醒复核，而不是静默放过；
* `BASELINE_LINES` / `BASELINE_FILES` 从 62/31 降到 **0/0**，只许下调。

### 55.3 新增 `table_reader.partition_files()`

不是所有读点都要「数据本身」。有一类读点要的是「分区 + 文件」这层结构：
逐日算 mtime、逐日数天数、逐文件原地改写。它们之前统一写成
`glob("date=*/part.parquet")`，同样漏流式命名。

`partition_files(table, start, end, *, data_dir)` 返回
`[(ISO 日期, 该日真实文件列表)]`，升序，跳过空壳分区。与 `read_table` 的分工：
要数据用 `read_table`（schema 合并、类型兜底都做好），要结构用 `partition_files`。

顺带修了 `table_reader` 一个自身缺陷：docstring 承诺「未登记表按 canonical_only
读并 WARN」，但 `_date_column` / `_registry_schema` 走的是 `get_schema()`，
对 `depth5` 这类未登记表直接抛 `KeyError`。改成 `TABLES.get()`，未登记表靠
`_probe_schema` 探测 footer 拿列。`depth5` 正是这次要迁移的表之一。

### 55.4 迁移清单（9 处 / 6 文件）

| 文件 | 函数 | 改成 |
| --- | --- | --- |
| `services/depth_service.py` | `_restore_from_parquet` / `_read_from_parquet` | `read_table("depth5", ...)` |
| | `_persisted_for_date` | `has_data("depth5", ...)` |
| | `_persist` | **不动**（写路径，落盘契约） |
| `services/regime_builder.py` | `detect_stale_dates` | `partition_files`，mtime 取 `max()` |
| | `enriched_date_set` | `partition_files` 收日期集合 |
| `services/schema_audit.py` | `_table_files` | `partition_files` 摊平全部文件 |
| `services/mining_schedule.py` | `_enriched_metadata` | `partition_files(root.name, data_dir=root.parent)` |
| `services/remove_etf_from_daily.py` | `main` | `partition_files` 摊平，保持逐文件原地写回 |
| `strategy/market_data.py` | `get_ext_timeseries` | `partition_parquets`（ext 表不在标准布局，不能套 `partition_files`） |

两处判断值得记下来：

1. **`mining_schedule` 的表名不能用 `"kline_daily_enriched"` 写死**。
   `_build_data_fingerprint_once` 对 ETF 走 `kline_etf_enriched`，写死会让 ETF
   指纹静默扫错目录返回空。改用 `root.name` / `root.parent`。
2. **`part.parquet` 不是 `sorted()` 后的第一个文件**。字符比较 `-`(0x2D) <
   `.`(0x2E)，所以 `part-stream-0.parquet` 排在 `part.parquet` **之前**。
   需要「优先正式文件」时必须显式 `next((f for f in files if f.name == "part.parquet"), files[0])`。

### 55.5 验证

* 定向回归（21 组关键词覆盖全部改动模块）：**1228 passed, 2 skipped**。
* 真实数据对拍，迁移前后逐项相等：
  * `depth5` 11-12 `(43, 7)` / 11-11 `(1, 7)`；
  * `enriched_date_set` 6508 天，集合完全相等；
  * `schema_audit._table_files` 6508 个文件，列表完全相等；
  * `mining_schedule._enriched_metadata` digest `9fba41c4…` 与旧实现**逐字节相同**；
  * `ext_data/*/timeseries` 4366 个文件，数量相等；
  * `kline_daily` 6508 分区 / 6508 文件。
* `python3 scripts/ops/upgrade_surface.py` ⇒ `OK: 所有官方文件改动都已登记`。

**环境坑**：沙箱里 polars 装成了 2.1.0，而仓库锁 `>=1.44,<1.45`。polars 2.0 移除了
`LazyFrame.collect(streaming=True)`，导致 6 个用例失败（`test_canonical_live_layering`、
`test_etf_minute_persistence`、`backtest/test_worker_process`）。在 HEAD 干净副本上
同样失败，确认与本次改动无关；降到 `polars==1.44.1` 后 28 个用例全绿。

### 55.6 仍未做

阶段 2 只覆盖了「`date=` 分区拼 `part.parquet`」这一类。同类但独立的一类是
**`glob("date=*")` 数天数**：空壳目录会被当成一天。这类在 `jobs/daily_pipeline.py`
（9 处）、`services/extend_history.py`、`api/kline.py` 等约 21 个文件里还有。
它不会读到错数据，只会让「已同步天数」偏大，优先级低于本次，留待阶段 3 一并处理。

## 56. 运行时去掉 LGDB 回退分支（2026-11-13）

### 56.1 为什么改

AxData 已是唯一数据平台（`preferences.json` 中 7 项路由全部为 `axdata`），
LGDB 回退分支只会在 AxData 抖动时把**陈旧/不同源**的数据混进结果，属于
「静默换用错误数据」的风险面，而不是可用性保障。用户决策：fuyao 不动，
TSP 运行时里的 LGDB 依赖全部改走 AxData，回退分支直接删除。

### 56.2 改了什么（只删回退分支，不新增逻辑）

| 文件 | 改动 | 净行数（删 / 增） |
| :--- | :--- | ---: |
| `backend/app/api/s10_premium.py` | 删 `_load_navs_lgdb` / `_lgdb_keys` / `_lgdb_get` / `_lgdb_latest_row` / `_lgdb_latest_daily`；删 LOF 现价兜底、名称回填、昨收回填三段 LGDB 日K 逻辑；净值只留 `axdata → local`。池配置 `available_etfs` 改由 AxData `fund_nav` 近 30 日代码清单提供（`_nav_codes_axdata`，与净值同 600s 缓存）。 | −115（−170 / +55） |
| `backend/app/services/s10_momentum.py` | 删 `_fetch_rows`（LGDB `日k:<code>:*`）与其进程内缓存；`compute()` 本地取不到时直接 `basis=unavailable`，`basis` 取值收敛为 `local_daily` / `local_daily+realtime` / `unavailable`。 | −37（−60 / +23） |
| `backend/app/services/index_sync.py` | 删 `_fetch_fund_names` / `_recent_trading_days`（LGDB 日K 取基金名称）与 `_LGDB_URL` 导入；基金码段名称优先级变为「现有维表 > AxData 维表 > symbol 兜底」。 | −84（−93 / +9） |
| `backend/app/services/quote_service.py` | 删 `_fetch_etf_realtime_via_bridge`（3021 桥 ETF 补齐）；`covers_etf_realtime` 仍保留为 provider 能力声明（AxData=True），未声明的源本轮 ETF 只来自自身。 | −68（−72 / +4） |
| `backend/app/services/read_model.py` | 路由值 `"lgdb"` → `"direct"`（语义是「源直连」，不再暗示 LGDB）。 | ±0（−6 / +6） |
| `backend/app/services/preferences.py` | `DAILY_EXT_SOURCES=("axdata",)`、`FUND_NAV_SOURCES=("axdata","local")`、`MONEYFLOW_SOURCES=("axdata",)`。旧值 `lgdb` 由 getter 自愈回默认；`save()` 本身不做白名单校验（只合并写入），所以旧值可能仍留在 `preferences.json` 里，但已不再被任何读取路径接受。 | ±0（−13 / +13） |
| `backend/app/api/moneyflow.py` | 删桥 `/moneyflow` 回退与 `BRIDGE_URL`；只读 AxData。 | −17（−23 / +6） |

### 56.3 明确不动

- ~~`backend/app/api/trades.py` —— 资金流水是 TSP 私有交易记录，AxData 无对应表，
  继续走 LGDB `资金流水` 表。~~ **2026-11-13 当日改判，见 §57**：私有账目留在
  TSP 本地，不进行情数据平台，读侧直接读 `data/user_trades/part.parquet`。
- 17 个 `lgdb_*.py` 回补/运维工具 —— 不属于运行时，删除是另一阶段的事。
- `services/lgdb_endpoint.py` / `services/lgdb_fetch.py` —— 仍被 `trades.py`
  与回补工具依赖。
- `data/data_sources/lgdb.yaml` —— 自定义源配置仍在，只是运行时不再引用它。

### 56.4 降级语义（删回退后的 fail-closed 行为）

| 场景 | 现在 |
| :--- | :--- |
| AxData `fund_nav` 空/失败 | 回退本地 `data/fund_nav/part.parquet`；两者都空 → 每只 `status=no_data` / `stale`，不伪造净值 |
| 本地 `kline_etf_daily` 缺该标的/停更/末尾缺日 | 动量 `basis=unavailable`，`slope/rank=null`；**不再跨源补数** |
| AxData `moneyflow` 失败 | 返回空行 + `error` 字段，面板显示空，不换源 |
| 未声明 `covers_etf_realtime` 的实时源 | 该源本轮只有股票，ETF 当日日K 等盘后聚合 |

### 56.5 验证（2026-11-13 实测）

- 全量后端测试：`5560 passed, 8 skipped, 4 xfailed`，0 failed / 0 error（339.46s）。
  基线为 `5561 passed, 8 skipped, 4 xfailed` + 9 个既有 collection error；收集项
  5573 → 5572，差额 −1 即 §56.6 里从 `CONSUMERS` 移除的 `index_sync` 参数化用例。
  既有 9 个 collection error 本轮未复现（它们来自未跟踪的 minute-basis-v5 脚本/
  测试，与本次改动无关，本次未动）。
- 功能验证（本机 AxData 8666 + 真实 `data/`，走真实启动路径 `refresh_cache()`）：
  - `s10_momentum.compute()` 池内 10 只全部 `basis=local_daily`，`kline_date=2026-11-13`，
    候选池 513290(rank1)/588000(rank2)；
  - `s10_premium` 端点：`count=10`，10 只全部有名称/现价/昨收/净值/溢价/涨跌幅，
    `nav_date` 2026-11-11/12，`warn_count=1`（501225 溢价 29.39% → `strong`）；
  - `_load_navs()` 10 只，`src=axdata:eastmoney`；
  - `_nav_codes_axdata()` 返回 2153 只（30 日窗口 4.3 万行，未撞 10 万行单页上限）；
  - `axdata_moneyflow.load_daily("600519.SH", days=5)` 正常返回 5 行。
- `ruff check`：改动文件 18 条告警，HEAD 为 23 条（只减不增）。
- `scripts/ops/upgrade_surface.py`：`OK: 所有官方文件改动都已登记`。

### 56.6 测试改动

| 文件 | 改动 |
| :--- | :--- |
| `tests/test_fund_nav_source_pref.py` | 回退顺序从四级改为两级；新增「两条都空 → 空表」与 `lgdb` 旧值自愈用例 |
| `tests/test_daily_ext_source_pref.py` | `lgdb` 从「可回滚」改为「不再合法」 |
| `tests/test_s10_momentum.py` | 去掉 LGDB 路径用例；`_rows` 改为本地表形态；新增固定序列斜率数值断言与「无 repo → unavailable」 |
| `tests/test_etf_instruments_preserve_fund.py` | 删 `no_lgdb` fixture 与全部 `_fetch_fund_names` 补丁；`test_lgdb_names_used_when_missing` → `test_missing_names_fall_back_to_symbol`（名称缺失回退 symbol）；`test_axdata_names_skip_lgdb_lookup` → `test_axdata_names_used_when_dim_missing`。用例数不变（11）。 |
| `tests/test_read_model.py` | 路由值断言 `lgdb` → `direct` |
| `tests/test_lgdb_endpoint_single_source.py` | `index_sync` 移出 LGDB 端点消费者清单 |

### 56.7 回滚

代码级回滚（`git revert` 本次提交）是唯一路径 —— 偏好开关已随分支一起删除，
**不再有 `fund_nav_source=lgdb` / `moneyflow_source=lgdb` 这类运行时回滚开关**。
若只是要临时避开 AxData，可把 `fund_nav_source` 设为 `local`（净值仍有本地表）。

## 57. 交易流水彻底脱离 LGDB：读本地 parquet，写本地 parquet（2026-11-13）

### 57.1 为什么改

用户决策：TSP 运行时彻底去掉 LGDB 依赖。行情数据走 AxData；**个人交易流水属于
私有账目，不是行情数据，不进 AxData**，留在 TSP 本地。

改前状态是「本地 parquet 主源 + LGDB 回退」的混合架构（§56.3 原本把它列为不动项）：
本地文件一旦缺失或读坏，`/api/trades` 会静默回退到全库前缀扫描（45~75s，且 18:00
同步期必然不可用），既慢又让「数据从哪来」变得不可判定。导入脚本也仍在双写 LGDB。

### 57.2 改了什么

| 文件 | 改动 | 净行数（删 / 增） |
| :--- | :--- | ---: |
| `backend/app/api/trades.py` | 删 LGDB 回退链路：`_load_all_lgdb` / `_lgdb_keys` / `_lgdb_get` / `_parse_key` / `_TABLE`，以及 `httpx`、`app.services.lgdb_fetch` 导入；`_load_all` 收敛为 `_load_local`。路径由模块常量改为 `_local_parquet()`，跟随 `settings.data_dir`（支持 `DATA_DIR` 覆盖，与桌面版/Docker 一致）。列表空态文案去掉 LGDB 字样。**API 参数与返回结构未变。** | −83（−95 / +12） |
| `scripts/trading/scripts/import_trades.py` | 删 `write_lgdb` 与其调用；导入目标只有本地 parquet。保留 Excel 解析、`(date,seq)` 去重、tmp + `replace` 原子替换；删掉因此不再需要的 `sys.path` 注入与 `os`/`sys` 导入。 | −23（−28 / +5） |
| `frontend/src/pages/Trades.tsx`、`lib/api.ts`、`lib/queryKeys.ts` | 注释与页面副标题的「LGDB 资金流水」改为本地流水（纯文案，无逻辑/契约变化）。 | ±0 |
| `docs/data-structure.md`、`docs/data-consumption-map.md` | `资金流水` 行改为「`data/user_trades/` 唯一来源」。 | ±0 |
| `backend/tests/test_trades_api.py`（新增） | 钉住 API 契约（字段集合/倒序/total 与 limit 语义/各过滤参数）、本地缺失时 fail-closed（空列表 + `error`，不回退）、health 口径、导入幂等与「不丢表里已有其它流水」。 | +190 |

### 57.3 降级语义

| 场景 | 现在 |
| :--- | :--- |
| `data/user_trades/part.parquet` 不存在 | 列表返回 `{"items": [], "total": 0, "error": "本地交易流水表为空或不可用"}`；health `ok=false, source=none` 并提示跑 `import_trades.py`。**不回退任何远端源。** |
| parquet 损坏/读取异常 | 同上（WARNING 日志带异常原因） |
| 导入写盘中途失败 | 写 `.parquet.tmp` 后 `replace`；失败时旧文件保持不变，读侧不会读到半个文件 |
| 重复导入同一份导出 | `unique(subset=["date","seq"], keep="last")` 整表重写，行数不变；`updated_at` 会刷新为本次导入时间 |

### 57.4 验证（2026-11-13 实测）

- `grep -n "lgdb\|LGDB\|httpx" backend/app/api/trades.py` → 零命中；
  `scripts/trading/scripts/import_trades.py` 同样零命中。
- 真实数据前后对比（重启服务后走真实 HTTP，883 行全量）：
  `/api/trades?limit=5000` 改动前快照与改动后响应 **`items` 完全相等**
  （`a['items'] == b['items']` → `True`，`total` 883→883，字段集合一致）。
  health：`rows=883, days=328, first=2024-10-21, last=2026-10-30, source=local_parquet`；
  summary `count=96`；positions `count=2, total_cost=24946.02, cash_balance=23048.03`。
- 幂等（在真实表的**副本**上跑 `write_local`，不碰生产文件）：首次并入 877 条后
  总数 883，第二次仍 883，`unique(date,seq)=883`，无 `.tmp` 残留；
  除 `updated_at` 外 883 行内容与原件完全一致。
- `pytest tests/test_trades_api.py` 7 passed；`test_lgdb_endpoint_single_source` /
  `test_no_part_parquet_literals` / `test_openapi_contract` 共 31 passed（契约面未变）。
- `ruff check` 三个改动文件：All checks passed。

### 57.5 明确不动

- `backend/app/services/lgdb_fetch.py`、`lgdb_endpoint.py` 及 17 个 `lgdb_*.py`
  回补/运维工具 —— 仍有其他工具在用，只是 `trades.py` 不再 import 它们。
- `scripts/trading/scripts/s10_live_signal.py` 的 `fetch_current_holdings`
  仍读 LGDB 资金流水（交易脚本侧，独立于 TSP 运行时，另行处理）。

### 57.6 回滚

`git revert` 本次提交即可恢复「本地主源 + LGDB 回退」的混合架构；本地 parquet
schema 与内容未变，无数据迁移步骤。

## 58. 删除 12 个零运行时引用的 LGDB 回补工具（2026-11-13）

### 58.1 为什么改

用户决策：TSP 运行时彻底去 LGDB。§56 已删运行时回退分支、§57 已让交易流水改读本地
parquet，本阶段收尾：删除只剩测试引用、没有任何运行时调用点的回补/运维工具。
§56.3 / §57.5 把「17 个 `lgdb_*.py` 回补工具」列为不动项，本阶段推翻该结论。

### 58.2 删了什么

`backend/app/services/` 下 12 个文件（2482 行）：

| 文件 | 行数 |
| :--- | ---: |
| `lgdb_clean_ext_tables.py` | 112 |
| `lgdb_finalize_pct.py` | 152 |
| `lgdb_rebuild_ext_split.py` | 200 |
| `lgdb_recalc_preclose.py` | 246 |
| `lgdb_trim_ext_columns.py` | 92 |
| `backfill_minute_from_lgdb.py` | 136 |
| `lgdb_adj_factor_backfill.py` | 210 |
| `lgdb_backfill_lof_minute.py` | 249 |
| `lgdb_daily_ohlcv_backfill.py` | 285 |
| `lgdb_minute_backfill.py` | 296 |
| `lgdb_quality_audit.py` | 380 |
| `lgdb_fetch.py` | 124 |

删除判据：`grep -rnE "^\s*(from|import)\s+.*<模块名>" backend/ scripts/ --include='*.py'`
在排除自身后为空；`backend/app/jobs/`、`api/`、`plugins/`、`main.py` 零命中。

**保留 5 个**（有运行时/脚本依赖）：`lgdb_endpoint.py`（端点真源）、
`lgdb_daily_ext_backfill.py`（jobs 调度 + 3 个 `scripts/ops` 修数脚本）、
`lgdb_date_index.py`、`lgdb_backfill_lof_etf.py`（`scripts/ops/repair_etf_daily_missing.py`
等在用）、`lgdb_ext_backfill_mp.py`。这 5 个均不依赖已删的 `lgdb_fetch.py`。

### 58.3 同步清理

| 文件 | 改动 |
| :--- | :--- |
| `backend/tests/test_lgdb_endpoint_single_source.py` | `CONSUMERS` 从 9 项收敛为 2 项（`lgdb_backfill_lof_etf` / `lgdb_daily_ext_backfill`）；`DELEGATING_MODULES` 原样保留为「不许重新写死地址」护栏 |
| `backend/tests/test_lgdb_fetch.py` | 整体删除（被测模块已删，9 个用例） |
| `backend/tests/test_no_part_parquet_literals.py` | **不改**：`services/lgdb_` 白名单仍被保留的 3 个回补脚本命中（实测 10 行），删除后 `test_no_new_partition_part_parquet_reads` 会失败 |
| `docs/upgrade-manifest.yaml` | 删 `new_modules` 中 `backfill_minute_from_lgdb.py` / `lgdb_fetch.py` 两条（`test_upgrade_manifest.py` 要求清单路径必须存在） |
| `docs/data-structure.md` | 删 `lgdb_backfill_lof_minute.py` 的脚本书（该路径本就不存在） |
| `.agents/skills/tsp-verify-data-source/{SKILL.md,references/units.md}` | 股→手换算说明去掉两个已删文件名，保留 `floor` vs `round` 的事实 |

### 58.4 验证（2026-11-13 实测）

- 删除前定向基线：`test_lgdb_endpoint_single_source` / `test_lgdb_fetch` /
  `test_upgrade_manifest` / `test_no_part_parquet_literals` → 40 passed。
- 删除后全量后端测试：见本次任务报告（基线 `5567 passed, 8 skipped, 4 xfailed, 0 errors`）。
- `ls backend/app/services/lgdb_*.py` → 仅剩 5 个保留文件；
  `grep -rn "lgdb_fetch" backend/app/` → 零命中。

### 58.5 回滚

`git revert` 本次提交即可恢复 12 个工具与 `test_lgdb_fetch.py`；未改动任何业务代码、
数据文件或 Parquet schema，无迁移步骤。

## 59. 删除日K扩展回补工具（LGDB → AxData 迁移第 1 批，2026-11-13）

### 59.1 为什么改

用户决策：TSP 里所有 LGDB 依赖全部改到 AxData，包括最后 5 个历史回补工具。
本批处理其中 2 个**已有 AxData 等价实现**的工具：

| 工具 | 行数 | 状态 |
| :--- | ---: | :--- |
| `lgdb_daily_ext_backfill.py` | 680 | 删除（写入方已由 `axdata_daily_ext` 接管） |
| `lgdb_ext_backfill_mp.py` | 227 | 删除（多进程只为绕 LGDB 的 GIL 瓶颈，AxData 一次查一天无此问题） |

### 59.2 解耦：表契约搬进独立模块

`axdata_daily_ext.py` 原先直接 import 那 6 个符号，删源文件前必须先解耦。
新增 `backend/app/services/kline_ext_schema.py`，**逐字搬运、不改逻辑**：

| 符号 | 说明 |
| :--- | :--- |
| `TABLE` | `kline_daily_ext` |
| `ETF_TABLE` | `kline_etf_daily_ext` |
| `SCHEMA` | 17 列 polars schema |
| `classify()` | stock / etf 分流（维表都没有时兜底 etf） |
| `load_symbol_sets()` | 维表优先，缺失退回历史日K并集 |
| `write_partition()` | 写 `date=*/part.parquet`，合并去重 + canonical 守卫 |

**`assert_canonical_write_path(..., "lgdb_ext_backfill")` 的 owner 名保持不变** ——
它是这两张表的 canonical owner（`schema_registry` / `data_catalog` 同此），不是
「谁在写」的记录；改名会让所有历史修复脚本一起被守卫拒绝。

`FUND_TABLE` 别名与 `WORKERS` 常量未搬（前者零消费者，后者只服务已删的 LGDB 并发路径）。

### 59.3 消费者改动

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/axdata_daily_ext.py` | import 改指 `kline_ext_schema`（业务逻辑零改动） |
| `backend/app/jobs/daily_pipeline.py` | Step 2.4 删掉不可达的 `else: backfill_dates(...)` 分支（`DAILY_EXT_SOURCES` 自 §56 起只有 `axdata`） |
| `scripts/ops/audit_ext_boundary.py` | `load_symbol_sets` 改指新模块 |
| `scripts/ops/repair_ext_boundary.py` | `SCHEMA` / `load_symbol_sets` 改指新模块；`fetch_symbol_day`（LGDB 逐标的取数）改为复用 `axdata_daily_ext.fetch_day_rows` + `rows_to_ext`，并删掉只为 LGDB 并发服务的 `--workers` |
| `backend/tests/test_lgdb_endpoint_single_source.py` | `CONSUMERS` 从 2 项收敛为 1 项 |
| `backend/tests/test_lgdb_ext_classification.py` → `test_kline_ext_classification.py` | 改名 + import 改指新模块 |
| `backend/tests/test_lgdb_daily_ext_ref_close.py` → `test_kline_ext_schema_write.py` | 删掉随 `fetch_symbol_day` 一起消失的用例，补 `write_partition` 幂等/列序断言 |
| `backend/tests/test_ext_backfill_day_resolution.py` → `test_lgdb_date_index_probe.py` | 删掉 `symbols_for_day_plus` 四级兜底链的用例（被测函数已删），只留 `probe_day` 三态语义 |
| `backend/tests/test_ext_backfill_pipeline.py` | 源码断言从 `backfill_dates` 改为 `export_day`，新增「不得写回 LGDB 分支」 |
| `backend/tests/test_no_part_parquet_literals.py` | 新模块的读点改用 `partition_parquets`；`write_partition` 登记 `WRITE_PATHS` |

### 59.4 文档同步

`docs/upgrade-manifest.yaml`（`lgdb_daily_ext_backfill.py` → `kline_ext_schema.py`）、
`docs/data-dictionary.md`、`docs/upgrade-playbook.md`、`docs/axdata-integration-design.md`、
`docs/etf-gap-execution-plan-2026-11-10.md`、`.agents/skills/tsp-verify-data-source/`
两处股→手换算说明。

### 59.5 验证（2026-11-13 实测）

- `ls backend/app/services/lgdb_*.py` → 3 个：`lgdb_endpoint` / `lgdb_date_index` /
  `lgdb_backfill_lof_etf`（对应第 2、3 批）。
- `grep -rn "lgdb_daily_ext_backfill\|lgdb_ext_backfill_mp" backend/app/ scripts/ --include='*.py'`
  → 零命中。
- 全量后端测试：见本次任务报告（基线 `5553 passed, 8 skipped, 4 xfailed`）。
- `ruff check`（改动文件，仓库配置）：新模块与两个测试 0 告警；`daily_pipeline.py`
  告警数 15 → 14（只减不增）。

### 59.6 回滚

`git revert` 本次提交即可恢复两个工具；`kline_ext_schema.py` 是纯搬运，回滚后
`axdata_daily_ext` 的 import 需一并指回。无数据文件或 Parquet schema 变更。

## 60. 删除最后 3 个 LGDB 模块（LGDB → AxData 迁移第 3 批，2026-11-14）

### 60.1 为什么改

第 1 批（§59）删了日K扩展回补两个工具，第 2 批建了 `axdata_date_index.py` /
`axdata_backfill_lof_etf.py`。本批把这三个文件的消费者全部切到 AxData 版，
然后删除文件，TSP 代码侧自此**没有任何 LGDB 直连**。

| 删除文件 | 行数 | 替代 |
| :--- | ---: | :--- |
| `backend/app/services/lgdb_date_index.py` | 260 | `axdata_date_index.py`（直读年分区，无缓存） |
| `backend/app/services/lgdb_backfill_lof_etf.py` | 533 | `axdata_backfill_lof_etf.py`（`write_into` 原语随迁） |
| `backend/app/services/lgdb_endpoint.py` | 31 | 无（端点常量，零消费者后无意义） |

### 60.2 写入口径原语随迁

`lgdb_backfill_lof_etf.write_into` / `_merge_partition_frame` 与数据源无关，
只做「按日合并 + 只增不删 + 缺品守卫」，但有 3 个运维脚本在用，**不能跟着删**。
逐字搬进 `axdata_backfill_lof_etf`（A12 口径不变），并把
`_previous_partition_symbols` 的 `glob("date=*/part.parquet")` 改成
`partition_files()` —— 旧写法匹配不到 `part-stream-{i}.parquet`，刚写第一天的
参照日会被当成空。`assert_canonical_write_path` 的 owner 仍是 `etf_daily_pipeline`。

### 60.3 消费者改动

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/axdata_backfill_lof_etf.py` | 新增 `write_into` / `_merge_partition_frame` / `_previous_partition_symbols`；docstring 去掉对已删文件的指向 |
| `backend/app/services/axdata_date_index.py` | 新增 `main()` / `resolve_data_root()`，`python -m` 可跑；docstring 去掉旧模块名 |
| `scripts/ops/repair_etf_daily_missing.py` | 权威源 LGDB → AxData `daily`（`query_paged` + `daily_from_rows`）；**删掉 `volume ÷ 100`**（AxData 已是手）；`source` 标记 `lgdb` → `axdata` |
| `scripts/ops/backfill_etf_daily_from_tdx.py` | `write_into` 改指新模块 |
| `backend/scripts/repair_etf_daily_pollution.py` | 直连 LGDB 7899 → AxData `daily`；`load_index()` 读 LGDB 索引缓存整段删除；`SCHEMA` 就地声明（不再从被删模块借） |
| `backend/app/services/symbol_codec.py` | 两处注释改为描述性文字，不保留对已删文件的 import 语义 |

### 60.4 测试

| 文件 | 处理 |
| :--- | :--- |
| `test_lgdb_date_index_cache.py` → `test_axdata_date_index.py` | 重写：mtime 过期/重建/降级语义随 LGDB 缓存一起消失；改测「后缀、日期键归一、只读指定分区、失败降级 `{}`」（12 例） |
| `test_lgdb_date_index_probe.py` | 删除（`probe_day` 是 LGDB 单键探测，AxData 按日查询不需要） |
| `test_lgdb_endpoint_single_source.py` | 删除（「端点单一真源」语义已不存在） |
| `test_lgdb_daily_index_staleness.py` | 删除（同上，缓存已不存在） |
| `test_lgdb_backfill_write_into.py` → `test_etf_daily_write_into.py` | import 改指新模块，`fill_columns` 示例改 `axdata` |
| `test_etf_daily_no_stock_pollution.py` | 三道防线改测 AxData 版：`to_symbol` 后缀、`load_universe` 只认维表、`write_into` 白名单/删除域 |

### 60.5 守卫与文档同步

`test_no_part_parquet_literals.py` 删掉 `services/lgdb_` 白名单（该前缀已无文件，
留着等于永久豁免将来同名文件）；`docs/upgrade-manifest.yaml` 两条 `lgdb_*` 换成
`axdata_backfill_lof_etf` / `axdata_date_index`；`docs/upgrade-playbook.md`、
`docs/data-dictionary.md`、`docs/data-structure.md`（4 处）、`docs/agent-facts.yaml`
（`lgdb.endpoint` 的 note）、`AGENTS.md`（数据源表 2 行）、
`.agents/skills/tsp-verify-data-source/`（股→手说明）同步更新。

### 60.6 验证（2026-11-14 实测）

- `ls backend/app/services/lgdb_*.py` → 无输出。
- `grep -rn "lgdb_date_index\|lgdb_backfill_lof_etf\|lgdb_endpoint" backend/ scripts/ --include='*.py'`
  → 仅 `symbol_codec.py` 两行历史说明，无 import、无调用。
- `python -m app.services.axdata_date_index --year 2026` → 208 天 / 1,561,450 条。
- `python -m app.services.axdata_backfill_lof_etf --help` / `repair_etf_daily_missing.py --help` → exit 0。
- `repair_etf_daily_missing.py --date 2026-11-12 --data-dir <合成缺口> --dry-run`
  → 缺 20 只、AxData 取回 20 只（真实 8666 端点，未写盘）。
- `repair_etf_daily_pollution.py --dry-run` → 4 天各取回 2062~2071 只，删除 0 行。
- 全量后端测试：`5524 passed, 8 skipped, 4 xfailed`（基线 5544；差额 = 删 29 个
  LGDB 用例 + 新增 12 个 AxData 索引用例 − 污染测试 3 个参数化用例）。
  另有一次全量跑出现 `test_data_integrity_api.py` 2 个用例失败，单跑 3/3 通过、
  再次全量通过 —— 该文件与本批改动零交集（无 lgdb/axdata 引用），是既有的
  15s 轮询超时抖动。

### 60.7 回滚

`git revert` 本次提交即可恢复三个模块与四个测试；`write_into` 是逐字搬运，
回滚后调用方 import 需一并指回。无数据文件或 Parquet schema 变更。

## 61. 上游 v0.4.3 升级嫁接（2026-11-29）

把仓库从 v0.3.37(f9cb383c) 升级到 tag v0.4.3(740722a6)。上游五个 `tivelo-*` 包
（data/market-cn/backtest/contracts/extensions）原样落地，本地外挂按逐点嫁接保留；
一次 `git merge --no-ff --no-commit v0.4.3` 解决 33 个文本冲突，最终只生成一个 merge
commit（基线 `docs/upgrade-manifest.yaml` 同步改为 v0.4.3）。

### 61.1 冲突逐文件裁决

- **纯采官方**：`frontend/src/components/Layout.tsx`（本地只剩权限位差异）、
  `frontend/src/pages/Dashboard.tsx` 的官方类型、`backend/app/jobs/daily_pipeline.py`
  的 `pl.read_parquet(path, glob=False, columns=…)` + 无参 `filter_halt_days`。
- **官方骨架 + 本地嫁接（后端）**：
  - `indicators/pipeline.py`：删除本地 `filter_halt_days` 函数体，改为
    `from tivelo_data.legacy.frame import filter_halt_days, halted_day`；新增全仓唯一
    `_halt_mask(df, *, asset_type)`（stock 走官方 `halted_day`，index/etf 只判
    open/high 归零）；`compute_enriched` 保留 `asset_type: str = "stock"` 形参并改调
    `_halt_mask`；`compute_enriched_single` 保持无参官方调用。
  - `market_time.py`：官方 `sys.modules[__name__] = _implementation` shim + 本地
    `in_continuous_session`（走本地交易日历）与 `in_intraday_write_window`（9:15-15:05），
    替换模块前挂到 `_implementation` 上。
  - `tickflow/repository.py`：采官方 `_parquet_view_sql`/`parquet_glob`/`defer_database`，
    补回 `kline_*_live`/`depth5` 视图与 live/分钟 glob；保留 `partition_day_files`/
    `partition_parquets`/`minute_partition_files` 多分片读、`_assert_writer`/
    `assert_canonical_write_path`、`get_daily_closes`、`chart_history_version`；
    `get_minute_by_dates(include_live=False)` 与 `_read_minute_dates(include_live=False)`
    贯通。
  - `services/kline_sync.py`：官方 month= staging 分区循环 + 本地
    `assert_canonical_write_path`/`part-stream-{i}.parquet` 写守卫；`_write_minute_partition`
    以官方函数体为骨、外包 `_minute_write_lock`；单股补齐保留
    `in_intraday_write_window` 分流 today→live / hist→canonical。
  - `data_integrity.py`：`DAILY_REQUIRED`/`_daily_validation`/`invalid_daily_rows` 改为
    包装官方 `tivelo_data.legacy.daily_validation`，债券 `bond_symbols` 成交量豁免由本地
    `_bond_volume_exempt` 施加；保留 `accepted_gap`/`pending_issues`/`_scan_calendar`/`known_gaps`。
  - `daily_health.py`：`ASSET_LABELS`/`DailyIntegrityError`/`_path` re-export 官方包，
    保留本地放宽 kind 的 `_read`/`snapshot`（symbol_regression 可读）与本地
    `assert_usable`/`_prune_entries`/`prune_stale_state`/`_closed_day_keys`。
  - `minute_adjust.py`：官方 `MinutePriceBasisError`/`legacy_minutes_at_trade_price` 与本地
    v5 定性/修复（`classify_rows`/`classify_symbol_day`/`repair_symbol_day` 等）并存；
    迁移读日K/分钟分区保留 `read_table`/`partition_parquets` 多分片。
  - `ext_pull.py`：以官方 `fetch_and_ingest` 骨架为准，抽 `_fetch_via_collector` 包住
    collector 分支，collector 与 legacy 两分支均 try/except → `mark_ext_stale` 后 re-raise
    （D19 stale 语义不丢）；保留官方 `execute_and_record_pull`/`PullOutcome`。
  - `ext_data.py`/`api/ext_data.py`：保留本地 manifest 全套（`_ext_manifest_path`/
    `read_ext_manifest`/`mark_ext_stale`/`ext_snapshot_status`/`EXT_SNAPSHOT_VERSIONS` 归档）
    与多分片读（`partition_parquets`/`minute_partition_files`），接收官方
    `build_code_lookup`/`empty_ext_dataframe`/`if not df.is_empty()` 守卫/`dates` 字段。
  - `factors/ext_factors.py`、`strategy/market_data.py`、`services/screener.py`、
    `depth_service.py`、`sector_rotation.py`、`regime_builder.py`、`market_mainline.py`、
    `minute_gaps.py`、`minute_refresh.py`、`daily_bootstrap.py`、`repair_daily.py`、
    `index_sync.py`、`preferences.py`：均「官方 glob=False/parquet_glob 骨架 + 本地多分片
    `partition_parquets`/`read_table`/`include_live`/写守卫/债券豁免/`get_etf_minute_sync_enabled`
    + 官方 `get_stock_preview_daily_bars` 等新增」逐点合并。
- **官方骨架 + 本地嫁接（前端）**：`router.tsx`（删 `pages/Regime` 懒加载与路由，保留
  s10/trades）、`lib/navigation.ts`（删 `/regime`，保留 s10/trades）、
  `dashboard/registry.tsx`（保留 `s10-premium` widget 与 `ShieldCheck`，收回官方图标集；
  `DashboardPreviewSource` 补 `'s10'`）、`dashboard/shared.tsx`（`SectionTitle` 采官方
  `{to,label}` action，本地 S10 ReactNode 改名为 `actionNode`）、
  `pages/Dashboard.tsx`（删除已与官方等价的本地 `PreviewSource`）、
  `lib/api.ts`（本地 s10/trades/wb 方法与官方 engineJob*/engineSchedule* 并存）、
  `custom/abnormal/Page.tsx`（本地 `Radar`/`AuctionScanCard` 与官方
  `ExtensionSlot abnormal.auction.extra` 并存）。

### 61.2 删除/重命名项及官方对应物

- 本地 `filter_halt_days(df, *, asset_type=…)` → 官方 `tivelo_data.legacy.frame.filter_halt_days`
  + 本地调用点 `_halt_mask`。
- 上游 `pages/Regime.tsx|css` R 重命名为 `custom/market-regime/*`；router/navigation 的旧
  `/regime` 引用同批清除（改由扩展注册接管）。
- 上游删除 `backend/tests/backtest/test_max_hold_exits.py`、`packaging/icon.icns|ico`；
  `packaging/tsp.spec`/`tsp.iss` 只引用 `brand/icon.*`。无残留真实引用。

### 61.3 保留项

- S10 溢价/动量（卡 + 完整页 + 配置/历史 API）、交易流水（trades）、任务看板（wb-tasks）、
  异动页竞价扫描与行业/概念增强、指数页 `prevClose` 的 `selectedIdx > 0` 语义、
  K 线盘中 live 层与多分片写读、写路径 owner 守卫、`_minute_write_lock`。
- 数据形态：所有分区读取仍兼容 `part-stream-{i}.parquet`，不落后为单 `part.parquet`。

### 61.4 执行偏差

1. `compute_enriched` 恢复官方签名之外的本地形参 `asset_type: str = "stock"`；停牌判据
   下沉到本地 `_halt_mask`（唯一定义在 `pipeline.py`）。已登记 `core_patches`。
2. `data_integrity.CLOSE_CUTOFF` **保留本地 15:00**（官方包默认 15:30）。实跑
   `test_data_integrity` 证明 15:30 会把 15:00-15:30 的收盘定版误判为盘中快照，触发
   全市场重拉；本地 15:00 与 `quote_service._FINAL_BOUNDARY["close_final"]` 对齐。
3. `get_minute_by_dates` 保持本地「marker 存在时对外返回原始价」口径；官方新增用例
   `test_backtest_legacy_anchor_and_raw_partitions_use_exchange_prices` 末条期望由
   `[8.]*3`（官方默认投影）改为 `[10.]*3`（本地原始价）。
4. `kline_sync` staging 合并改用 `scan_daily_parquet(files)`（官方 `glob=False` 单文件
   读会因混入实时 `quote_ts` 列抛 SchemaError），语义等价于官方按存储 schema 合并。
5. `_persist_daily_chunks` 发布统一走 `repo.append_daily(..., writer="daily_pipeline")`：
   官方月级 staging（v0.4.1）不再按「整月文件」移动 —— 同月第二个交易日会移动已被
   搬走的 staging 文件（`FileNotFoundError`）；逐日 append 同时满足 canonical 写路径
   守卫（`assert_canonical_write_path`）与本地 owner 校验。读侧 `reload_minute_day`
   与 `entry_inputs.inventory` 改走 `partition_day_files`/`partition_parquets`（认
   `part-stream-*`），只保留写目标字面量并登记 `test_no_part_parquet_literals` 写路径。
6. `_daily_partition_files` 入参改为未转义的目录 `Path`（原先把 `parquet_glob` 转义后的
   `[[]` 字符串当路径解析，含 `[` `]` 的目录会静默回退全量 glob），显式文件列表
   `scan_enriched_parquet(..., glob=False)`。官方 `test_market_data_paths` 由此转绿。
7. 分钟 reload 校验 `required` 改用 `core_schema.MINUTE_PROVIDER_COLS`（8 列）：
   `source` 由归一/落盘层补齐，不应要求上游帧提供（官方用例只给 8 列）。
8. 官方测试按本地守卫补充：`append_daily`/`_merge_adj_factor_store`/`_write_daily_partition`
   显式传 writer；发布路径用例改用真实 `KlineRepository`；`test_axdata_provider_daily`
   期望分区名由 `part-*` 改为 `part.parquet`。
9. `tickflow/repository.py` 保留官方重复的 `@property db`（第二处返回 `self.store.db`），
   未删以维持官方原样。
10. `market_mainline` 补回 `parquet_glob` 导入（合并时遗漏会导致 ST 风险名单恒空，
    进而 mainline/regime 的 ST 剔除用例失败）。
11. 测试按本地契约/环境适配：`test_external_source_routing` 的 `full_minute` 计数加 1
    （本地 `get_intraday_batch` 先探一个标的）；`test_axdata_provider_realtime` 改断言
    批次划分而非完成顺序（并发取数）；`test_trading_day` 不再写死仓库根名 `tsp`
    （worktree 名为 `v043-upgrade`）；`conftest._guard_real_preferences_untouched`
    改盯会话启动时捕获的真实路径，避免上游 `settings.data_dir` 泄漏造成误报。

### 61.5 验证（2026-11-29 实测摘要）

- 依赖：`uv sync --frozen` 后 `import tivelo_data, tivelo_market_cn, tivelo_backtest,
  tivelo_contracts, tivelo_extensions` 成功；`import app.main` 成功。
- 定向：`test_tivelo_data_bridge/test_data_integrity/test_minute_adjust/
  test_openapi_contract/test_layering_no_service_to_api` 全通过。
- `backend/.venv/bin/python scripts/ops/upgrade_surface.py --baseline v0.4.3` → 退出码 0，
  「所有官方文件改动都已登记」。
- `scripts/ops/probe_data_routing.py --check` → `daily=axdata;realtime=axdata;…` 退出码 0。
- 前端：`npx tsc --noEmit` 通过；`pnpm build` 通过；`npx vitest run` 994/995 通过，
  唯一失败 `StockPreviewDialogContent.test.tsx` 与本升级无关（主仓同一用例同样失败，
  系 MoneyflowPanel fetch 错误态在未包裹 act 的异步更新，属既有环境抖动）。

### 61.6 回滚

回滚本次 merge 提交即可恢复 v0.3.37 基线；`docs/upgrade-manifest.yaml` 的 baseline 同步
改回 f9cb383c。无 Parquet schema 或数据文件变更。

## 62. 历史数据起点改为 2000-01-04（2026-11-29）

### 62.1 起因

v0.4.3 升级重启后，`assert_usable()` 阻断全部计算，报「指数日K在 2026-11-26 有未完成
修补或重算」。排查确认这不是升级引入的：

| 检查 | 结果 |
| --- | --- |
| axdata `index_daily` 11-26/11-27 | count = 0（11-24/11-25 正常） |
| 本地 `kline_index_daily` 最新分区 | `date=2026-11-25`（股票/ETF 已到 11-27） |
| 升级前是否已报错 | 是，11-26 09:25 起同形态告警持续 |
| bond 分类嫁接是否失效 | 否，维表 16 只 bond / 583 只 equity，399299.SZ 正确为 bond |

清掉 11-26/27 两条 `missing` 后，扫描窗口退到 **1992-02-13**：状态文件里 968 条
index 条目中，大量是 1990s 的 OHLC 不自洽（上证早期报价规则与现行判据不兼容）。

### 62.2 用户决策与执行

用户 2026-11-29 决定：**2000 年之前的数据全部不要**。据此：

| 表 | 删除分区 | 新的首分区 |
| --- | --- | --- |
| `kline_daily` | 1333 | `date=2000-01-04` |
| `kline_daily_enriched` | 1333 | `date=2000-01-04` |
| `kline_daily_ext` | 2308 | `date=2000-01-04` |
| `kline_index_daily` | 1324 | `date=2000-01-04` |
| `kline_index_enriched` | 1324 | `date=2000-01-04` |

删除前全部 tar 归档并逐表核对「磁盘分区数 == 归档 parquet 数」：
`.cao/rollback/pre1996-*.tar.gz`、`pre2000-kline_daily_ext-*.tar.gz`。
释放约 107 MB。

> 执行偏差（如实记录）：第一次删除时通配符写成 `date=19[0-9][0-9]-*`，
> 连带删掉了 1996–1999 四年（本意只删 1995-12-31 及以前），且这四年未进备份。
> 因用户随后把口径改为「2000 年之前不要」，最终结果与意图一致；axdata 源端
> 仍保有 1996–1999 完整数据（抽查 1996 年 237 行 / 1999 年 668 行日K、指数
> 14–15 行），需要时可按需回补。

### 62.3 000025.SH 历史截断

清理 2000 年前条目后，剩余 941 条全部指向同一只指数：

- **000025.SH（180 基建）** 2005-01-04 ~ 2008-12-31 共 971 个交易日 OHLC
  系统性不自洽（2006-01-04：`high 822.44 < low 832.11`；2005-01-04：
  `close 859.06 < low 859.97`），且 axdata 源端现已无这些行 → 属发布早期
  历史数据缺陷，不是写入错误。
- 判断依据：该指数 2008-12-31 当天已恢复自洽，2009 年起完全正常，说明坏段
  边界干净。

用户拍定直接删除这 971 行。`kline_index_daily` 与 `kline_index_enriched`
各删 971 行（每分区恰 1 行），其余 235 个品种原样保留，schema 逐列校验一致，
备份 `.cao/rollback/idx000025-*.tar.gz`。

另有 16 行分散缺陷（`000162.SH` 2019-06-25；`000170.SH`/`000869.SH` 2021 年
共 13 个交易日，数值偏差仅 ~0.05%，如 2021-01-05 `close 6670.97 > high 6667.42`），
同样按用户指令删除，备份 `.cao/rollback/idx-tail-*.tar.gz`。

### 62.4 登记

`docs/known-gaps.yaml` 新增两项（语义已验证）：

- `history-start-2000-intentional`：`table: "*"`、`status: open`。
  **刻意不参与机器匹配** —— `known_gaps.matching_gap` 要求 table 精确相等，
  `*` 不会命中任何 table（实测 `kline_daily/1995 missing` 返回 None），
  作用只是文档留存，防止后来者把「2000 年前无数据」误判为缺口去重拉。
- `index-000025-truncated-2026-11-29`：`table: kline_index_daily`、
  `kind: invalid`、`since 2005-01-04` / `until 2008-12-31`、
  `symbols: [000025.SH]`、`status: accepted`。实测仅命中该标的该区间，
  同日 `000001.SH` 的同类问题仍按普通问题处理（不被掩盖）。

### 62.5 验证（2026-11-29 实测）

- `daily_health.assert_usable(root, at)`：index / stock / etf **三类全部放行**。
- 指数端点：`000001.SH`（equity）、`399299.SZ`（bond）、`000025.SH`（equity）
  均返回 `source=index_enriched` 且 rows 正常，此前 `daily_integrity` 报错消失。
- 8 个外挂接口全部 HTTP 200 且命中预期键（S10 / trades / task-registry /
  abnormal×2 / market-recap reviews / data integrity / overview market）。
- 服务 `/health`：`version 0.4.3`、`status ok`。

### 62.6 回滚

数据回滚 = 解包对应 `.cao/rollback/*.tar.gz` 到 `data/<table>/`；完整性状态
回滚 = 还原 `data/user_data/daily_integrity_state.json.bak-pre2000`。
代码与 schema 无变更，无需回滚 merge 提交。
