# 二开变更台账（Secondary Development Changelog）

本仓库在上游官方版本之上叠加了二开改动。本文登记这些改动的落点、开关与默认态，供**升级前复核**使用。
约定与分级见 [`secondary-development.md`](secondary-development.md)；数据契约与验证要求见 [`CONTRIBUTING.md`](../CONTRIBUTING.md)。

## 0. 基线

| 项 | 值 |
| --- | --- |
| 二开基线上游 commit | `fa42005` |
| 已合并的上游 commit | `469fd31` |
| 二开分支 | `port/nas-a-tier` |
| **硬约束** | `data/` 必须保持纯 `date=YYYY-MM-DD/` 分区；**不得引入 `partition_layout.py`（`year=` 分区）** |

升级前先提交工作区（未提交内容不进入预演），再执行只读预检：

```bash
python3 scripts/upgrade_check.py <目标Tag或分支>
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
| 30 条自动化完整快照（含 prompt 全文） | `docs/workbuddy-automations-archive-2026-10-20.md`（36 KB） |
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
