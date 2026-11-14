# 上游升级与二次开发隔离手册

目标：升级官方版本时，能一眼看出「哪些是我们的外挂、哪些是改了官方文件、
哪些只是运行态数据」，把大爆炸式合并变成逐点复核。

机器可读清单：[`upgrade-manifest.yaml`](upgrade-manifest.yaml)。

> **第一原则（2026-11-11 起）：不动上游功能与结构。** 目标是「随时能升级到官方最新版」，
> 所以判断顺序永远是：能不能在**本地独占模块**里等价实现？能 → 不改官方文件；不能 → 才改，
> 且必须登记进 `core_patches`。已经在 `core_patches` 里的 72 个文件是历史欠账，不是许可。
>
> 一个具体的判断样本见 [`secondary-development-changelog.md`](secondary-development-changelog.md) §48.3：
> 「分区首写落 `part-stream-*.parquet`」这个问题本可以改 `kline_sync.py` 的写路径，
> 但 `kline_sync.py` 恰好是自 baseline 以来**上游唯一改过的后端文件** —— 在那里打补丁，
> 等于把升级时唯一的冲突从 1 处变成 2 处。最后改的是本地独占的 `services/pipeline_state.py`
> 的**读侧**，等价、零冲突面。

## 1. 先分清四层

| 层 | 目录 | 升级时怎么处理 |
| --- | --- | --- |
| 官方核心 | `backend/app/{api,services,jobs,tickflow,plugins,...}`、`frontend/src/{components,lib,pages,...}` | 有冲突的主战场；只看 `core_patches` 登记过的文件 |
| 源码级二开 | `backend/app/custom/`、`frontend/src/custom/` | 自动发现，不修改 `main.py` / `router.tsx`；升级时整目录保留 |
| 数据源插件 | `backend/app/plugins/<name>/` | 按 provider 契约独立；升级时核对契约版本 |
| 运行态数据 | `data/`（parquet、state、user_data、strategies、extensions 安装包） | 不参与代码合并；升级前备份，升级后校验 |

原则：

- **功能源码不要放进 `data/`**：`data/` 被 git exclude，放进去等于不评审、不版本化。
- **能外挂就外挂**：新页面/新路由/通知格式优先 `custom/`；新数据源优先 `plugins/`。
- **核心口径必须改核心**：像 `assert_usable`、写路径守卫这种所有计算
  都经过的规则，`custom/` 的启动钩子拦不住，只能 L3 修改并登记。
- **读侧能修就不改写侧**：写路径通常只有一个，读点可以有很多。修读点（在本地独占模块里）
  的冲突面是零，改写路径的冲突面是「上游一旦动这个文件就必炸」。

### 1.1 我们自己的功能在哪

> `data/` 是运行态数据目录，不是插件目录。**外挂指的是源码目录**
> （`custom/`、`plugins/`、独立 `scripts/ops/`），不是把 `.py` / `.tsx`
> 放进 `data/`。`data/` 被 git exclude，放进去等于不评审、不版本化。

| 功能 | 代码位置 | 层级 | 升级动作 |
| --- | --- | --- | --- |
| 助手、模拟盘执行、外部源码包 | `backend/app/custom/{assistant,paper_execution,source_packages}/` | L2 | 自动发现，整目录保留 |
| 个股分析、复盘、模拟盘、信号、监控、涨停梯队、概念/行业分析、财务、异常、批次 | `frontend/src/custom/*/` | L2 | 自动发现，整目录保留 |
| 数据源 Provider（fuyao / gtimg / LGDB 适配等） | `backend/app/plugins/<name>/` | L2/L3 | 按 provider 契约核对，不并入核心 |
| 数据完整性 / known-gaps / 分区审计 / schema 审计 | `backend/app/services/` 的新增模块 + 72 个核心补丁 | L3 | 按 `upgrade-manifest.yaml` 的 `patch_points` 逐点合并 |
| 运维脚本（回补、清理、审计、升级校验） | `scripts/ops/` | 独立 | 原样保留；不依赖核心内部函数签名时无需合并 |
| 运行态数据、状态、用户策略、扩展安装包 | `data/` | 数据 | 升级前备份，升级后校验；不参与代码合并 |

判断新功能放哪：

1. 新页面 / 新路由 / 通知格式 / 局部 UI → `custom/`；
2. 新数据源 / 新 provider → `plugins/`；
3. 所有计算都经过的口径、门禁、写路径规则 → 核心源码 + 登记
   `core_patches`；
4. 一次性回补/清理 → `scripts/ops/`，不要把业务逻辑塞进 API 路由。

## 2. 当前冲突面

基线：`v0.3.34` 官方 tag 提交 `78def8bc`（2026-11-09 升级落地）。清单里的
`baseline.commit` 就是**上游 tag 本身**，不是我们自己的合并提交（合并提交是
`9f0531de`）；它是 `main` 的祖先，`main` 在它之后有 133 个本地二开提交，属常态。
审计时想对比更新的上游，用 `--baseline <上游 commit>` 覆盖。

> 2026-11-11 修正：这一段此前写的是 `v0.3.33` / `4f63c6cc`，是 v0.3.34 升级前
> 的旧值。`upgrade_surface.py` 现在也会校验这件事 —— 清单 baseline 若不在
> `HEAD` 的祖先链上就报 WARN，避免基线写着写着和分支脱钩。

> **谱系债 T0 已清偿（2026-11-07）**：`v0.3.31` 的官方 tag 此前不在 `main`
> 祖先链上（`e0d59133` 是单父手工吸收），导致直接 merge 下一个版本会重放
> 整个 v0.3.31。已用 `git merge -s ours --no-ff v0.3.31` 做了一次
> **record-only 合并**（`e7c23c38`，树完全不变）把 tag 接进祖先链，之后再
> merge v0.3.33 时文本冲突从 91 块降到 5 个文件。以后升级**先确认
> `git merge-base --is-ancestor <上一个 tag> HEAD` 为真**，否则先补这一课。

> **2026-11-06 v0.3.31 升级**：已按「官方实现为基线、本地只补上游没有的能力」
> 提交到 `main`（`e0d59133`）。ETF 分钟分表、`symbol=`→`date=` 迁移、null-datetime
> 清理已改由官方实现，本地重复代码已删除；`kline_sync.py` 只保留插件化实时
> 快照、分钟分区列对齐、gtimg 实时前置源 3 处增量。待办覆盖评估见
> [`upgrade-v0.3.31-impact-2026-11-06.md`](archive/upgrade-v0.3.31-impact-2026-11-06.md)。
>
> **2026-11-07 v0.3.33 升级**：合并面见
> [`secondary-development-changelog.md`](secondary-development-changelog.md) §40。
> 文本冲突 5 个文件（`api/kline.py`、`services/ext_data.py`、
> `services/quote_service.py`、`lib/api.ts`、`lib/kline.ts`）。

截至 2026-11-11（`scripts/ops/upgrade_surface.py` 实测输出，别照抄数字，跑一遍为准）：

- **72 个官方文件被改内容**（逐项见 `upgrade-manifest.yaml` 的 `core_patches`）；
- **66 个上游不存在的本地模块/脚本**（`new_modules`），其中被核心 import 的
  必须保留，否则启动即失败；
- 71 个文件只有权限位差异（本地整树 755 vs 上游 644），**不算分叉**，审计会跳过；
- 其余为新增测试和文档，不需要逐项登记。

> 2026-11-11 之前这个脚本报 6 个 `[FAIL] 官方文件被修改但未登记` —— 全是历史遗留的
> **隐性分叉**（`minute_normalizer.py` / `factors/ext_factors.py` / `mining_preflight.py` /
> `minute_gaps.py` / `screener.py` / `screener_work.py`）。这类「改了但没登记」正是升级时
> 最贵的东西：清单说没事，合并时才发现有冲突。现已全部补登记。**升级前必须让这个脚本
> 零 FAIL 再开始**。

按主题分组：

| 主题 | 主要官方文件 | 升级复核点 |
| --- | --- | --- |
| 数据完整性 / known-gaps | `services/daily_health.py`、`services/data_integrity.py`、`services/integrity_check.py`、`jobs/daily_pipeline.py`、`api/settings.py` | 状态文件结构、issue kind、**历史修补在当日同步之后且 try 包住**、窗口过滤 |
| 写路径 / schema | `tickflow/repository.py`、`data_providers/minute_normalizer.py` | 新增写入口是否绕过 `normalize_frame` / 品种守卫；分钟规范列必须含 `source` |
| 分区读取 | `factors/ext_factors.py`、`services/mining_preflight.py`、`services/minute_gaps.py` | 一律走 `partition_parquets()` / `partition_has_data()`，不得退回 `d / "part.parquet"` |
| 维表 / 数据源 | `services/index_sync.py`、`services/instrument_sync.py`、`plugins/fuyao/provider.py` | status 派生字段、ETF 复权窗口、provider 契约 |
| 数据回补（ETF 日K / 日期索引） | `services/axdata_backfill_lof_etf.py`、`services/axdata_date_index.py`、`services/kline_ext_schema.py` | 维表优先分类、`write_into` 写入纪律、AxData `vol` 已是手（**不再 ÷100**） |
| 状态 / 覆盖率 | `services/pipeline_state.py`、`api/data.py`、`api/financials.py` | `core_ready`、ETF 覆盖审计、连续未就绪熔断、`last_unready_trading_day`、财务三态 |
| 选股分钟层 | `services/screener.py`、`services/screener_work.py` | 只有盘中选股能 `include_live=True`；缓存签名必须覆盖 live 分区 |
| 前端契约 | `frontend/src/lib/api.ts`、`components/data/DataIntegrityPanel.tsx` | 报告字段 `accepted/report_only/observed` |
| 工具 | `scripts/ops/eltdx_gateway.py`、`scripts/trading/scripts/system_health_check.py`、`docs/scripts/gen_data_dict.py` | 8775 端口、H1~H4、26 表自动发现 |
| 行情时效 | `services/quote_freshness.py`、`api/kline.py`、`lib/quote-freshness.ts`、`lib/useQuoteClock.ts` | 空结果分支也要带 `quote_freshness`；`phase` 与 freshness 是两层语义 |
| S10 / 交易记录 | `api/s10_premium.py`、`api/trades.py`、`services/s10_*.py`、`pages/S10Premium.tsx`、`pages/Trades.tsx` | 上游无这些文件，属本地独占；升级只需确认 import 未断 |
| 挖掘进度 | `api/mining.py`、`services/auto_mining.py`、`services/mining_manager.py`、`lib/miningTask.ts` | L1 筛选在 run 线程内跑；`percent` 由 `done/total` 前端补算 |

校验命令：

```bash
backend/.venv/bin/python scripts/ops/upgrade_surface.py
```

- `[FAIL]`：官方文件改了但没登记，或清单路径已不存在 —— 必须先处理。
- `[WARN]`：新增文件未登记、清单条目与 baseline 无差异、清单 baseline 不在 `HEAD`
  祖先链上 —— 升级后逐条确认即可。注意 **`HEAD` 比 baseline 新不是 WARN**：
  baseline 是上次落地的上游 tag，本地二开提交本来就在它后面。
- `backend/app/custom/**`、`frontend/src/custom/**` 是二开自动发现目录，
  脚本会排除，不要求登记 `core_patches`。

分类口径（2026-11-07 修正，之前会刷出大量假 FAIL）：

| 情形 | 归类 | 是否 FAIL |
| --- | --- | --- |
| 上游有该文件，我们改了内容 | `core_patches` | 未登记则 FAIL |
| 上游此刻没有该文件 | `new_modules` | 否（只 WARN） |
| 只有权限位差异 | 忽略 | 否 |
| 上游 v0.3.33 新增、我们原样带入 | 忽略 | 否 |

## 3. 升级前

1. **备份工作区**（不包含 `data/`、`node_modules`、`.venv`）：

   ```bash
   tar czf /tmp/tsp-worktree-$(date +%Y%m%d-%H%M).tar.gz \
     $(git status --short | awk '{print $2}' | grep -v '^data/' | tr '\n' ' ')
   ```

2. **导出补丁**（含新增文件清单）：

   ```bash
   git diff > /tmp/tsp-local-$(date +%Y%m%d).patch
   git ls-files --others --exclude-standard > /tmp/tsp-new-files-$(date +%Y%m%d).txt
   ```

3. **确认当前基线是绿的**：

   ```bash
   cd backend
   env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV \
     uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q
   cd ../frontend && npx tsc --noEmit
   ```

4. **停服务**再合并，避免升级期间还有写盘任务：

   ```bash
   launchctl bootout gui/$(id -u)/com.tickflow.tsp
   ```

## 4. 升级中

1. 拉取上游后，先看 `git log --oneline <old-baseline>..<new-upstream> -- <core_patches 路径>`，
   判断哪些补丁点被官方动过。
2. **先保留 `new_modules`**：新增文件不会被合并覆盖；确认它们仍在，且被核心 import 的
   路径没有改名。
3. **再逐个处理 `core_patches`**：
   - 按 `patch_points` 找函数/方法，不要整文件 `ours` / `theirs`；
   - 官方已实现同等能力 → 删除本地补丁，跑对应 `tests`；
   - 官方改了函数签名 → 先改本地补丁的接线，再跑测试；
   - 新增写入口 → 必须复查 `normalize_frame`、品种守卫、`quote_ts` 合并语义。
4. **不要**把 `backend/app/custom/` 或 `frontend/src/custom/` 的目录复制进核心目录；
   它们是自动发现的扩展，留在原地。
5. 冲突解决后：

   ```bash
   git diff --check
   backend/.venv/bin/python scripts/ops/upgrade_surface.py --baseline <new-upstream>
   ```

6. 升级成功后再更新 `docs/upgrade-manifest.yaml` 的 `baseline`（commit / describe /
   version / recorded_at），并重跑校验。

## 5. 升级后验证

最低验证矩阵：

| 层 | 命令 / 检查 |
| --- | --- |
| 后端全量 | `cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q` |
| 前端类型 | `cd frontend && npx tsc --noEmit` |
| 前端面板 | `npx vitest run src/components/data/DataIntegrityPanel.test.tsx` |
| 前端构建 | `pnpm build`（若 pnpm 版本签名被网络拦截，用本地 `node_modules/.bin/vite build`） |
| 服务健康 | `launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp` 后 `curl -fsS http://127.0.0.1:8888/health` |
| 完整性 | `scan_recent_integrity()` 仍能报出已知坏分区；`assert_usable(stock/etf/index)` 均放行 |
| 日更 | 手动跑一次 `run_now`，确认历史修补失败只 WARN（`result["repair_failures"]`）而不阻断当日同步；`data/pipeline_state/<今日>.json` 里有 `attempts` 且 `trigger="manual"` |
| 熔断 | 造一个「连续 3 轮未就绪」的状态文件，确认 `_pipeline_retry` 停手且只推一次告警 |
| 自定义功能 | 打开 `frontend/src/custom/` 下实际启用的页面（个股分析/复盘/模拟盘等）做一次冒烟 |

## 6. 红线

- 不 `git reset --hard` / `git checkout -- .` / `git clean` / `git stash drop`。
- 历史 Parquet 重写必须先备份 + dry-run。
- 新写路径不得绕过 schema 归一化和品种守卫。
- 不把功能源码放进 `data/`；`data/` 只放运行态数据和已安装扩展包。
- 升级冲突不要用「整文件选一边」解决；按 `patch_points` 逐点合并。
- **不为了省事改上游文件**：先问「本地独占模块能不能等价实现」。能就不改（§48.3 是范本）。
- **`upgrade_surface.py` 有 FAIL 不开始升级**：未登记的官方改动 = 未知冲突面。
