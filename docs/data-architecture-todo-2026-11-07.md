# TSP 数据架构改造待办（2026-11-07）

> **状态：部分完成（2026-11-07 施工中）。** 下方「施工状态」只记录已跑过的验证；
> 未跑过的项不得视为完成。D11–D15、D19、D21 仍未开工。
>
> **基线：** `main` / `VERSION=v0.3.31` / 工作区干净（2026-11-07 开工前核对）。
>
> **关联文档：**
> [`data-contract-health-handoff-2026-11-06.md`](data-contract-health-handoff-2026-11-06.md)、
> [`todo-priority-2026-11-06.md`](todo-priority-2026-11-06.md)、
> [`data-structure.md`](data-structure.md)、
> [`data-dictionary.md`](data-dictionary.md)、
> [`data-source-landing-map.md`](data-source-landing-map.md)、
> [`data-consumption-map.md`](data-consumption-map.md)。

## 施工状态（2026-11-07）

| ID | 状态 | 实测证据 / 落点 | 剩余风险 |
|---|---|---|---|
| D01 | 完成 | `cat VERSION` → `v0.3.31`；`git status --short` 只有本轮数据架构文件；开工时 `curl :8888/health` 无响应（服务未启动，未把该状态当作健康） | 收尾未重启服务，`/health` 未复验 |
| D02 | 完成 | `schema_registry.py` 增加 `layer/owner/point_in_time/coverage_denominator/known_gaps/canonical_table`；`test_repository_schema_contract.py` 通过 | 历史表仍有 `owner=None`，只能逐表补 |
| D03 | 部分 | `repository._assert_writer()` 拒绝非 owner 写 canonical；`test_canonical_live_layering.py::test_canonical_writer_guard_rejects_non_owner` 通过 | 守卫只覆盖 `_write_daily_partition`；分钟/直写 parquet 路径仍未统一收口 |
| D04 | 完成 | 新增 `backend/app/services/data_catalog.py`；`test_data_catalog.py` 通过 | catalog 只登记主行情/净值，ext/financials 仍是 canonical_only 描述 |
| D05 | 完成 | 8 张 `*_live` 表由 registry 从 canonical 复制列；DataStore 注册 DuckDB 视图；layering 测试覆盖空表/写入 | live 与 canonical 列严格对齐，canonical 改列时必须同步 |
| D06 | 完成 | `quote_service`/`intraday_persist`/`minute_refresh`/`minute_shared_pull` 盘中写 live；`test_canonical_live_layering.py`、`test_intraday_persist_etf.py` 通过 | `minute_shared_pull` 对无 `datetime` 的降级帧按 live 落盘 |
| D07 | 部分 | `sync_daily_by_quotes` 改 `append_daily`；ETF 当日聚合改 live；canonical owner 已在 registry 登记 | LGDB 回补/指数同步等脚本仍直接写 canonical，未统一走 repository 守卫 |
| D08 | 完成 | 盘中 enriched 写 `kline_*_enriched_live`；`_refresh_*_enriched` 支持 canonical 优先、live 补缺；canonical 同日发布后 live 缓存让位 | live 磁盘只存窄表列，重启后需重算指标才能恢复完整展示列 |
| D09 | 完成 | `/api/kline/daily`、`/daily/latest` 支持 `phase=auto/canonical/live`，响应带 `phase/as_of/is_final/quality_flags/live_used`；`test_kline_daily_latest.py`、`test_kline_daily_provider_route.py` 通过 | `is_final` 对 live 历史分区按“非最终”处理，调用方需显式读 `phase` |
| D10 | 完成 | 回测面板走 `get_enriched_range()`（canonical 历史缓存）；盘中共用接口显式注入 live 只在 API 层 | 研究脚本若直接读 `*_live` 仍可绕过，需代码审查约束 |
| D11–D15 | 未开工（前置已清） | 2026-11-07 复核：`.15` 用 `administrator` 免密 SSH 可达；`sync_ready.json` 只有整清单 `manifest_lines/sha256`，`genman.py` 与 stockdb 自带 `.sync_manifest.json` 都是文件级、无表语义 → **每表水位必须查库，放 NAS 同步后用 `stockdb.service:7899` 自算**。`.15` 镜像已加看门狗并实测自愈（杀进程 10s 拉起） | 仍是下一阶段主工作；D14 切读窗口待定 |
| D16 | 完成 | 新增 `live_retention.py` + `scripts/ops/live_retention.py` + 03:30 调度；`test_live_retention.py` 通过 | 归档/删除只按分区目录，异常时 fail-closed |
| D17 | 完成 | `data_health.freshness_state()` 区分 `fresh/late/stale/no_update_expected`；`test_data_health.py` 覆盖四态与日历异常 | `cadence` 目前只区分 daily，盘中频率未单独建模 |
| D18 | 部分 | 新增 `data_health.daily_minute_cross_check()`（日K vs 分钟末根/汇总、单位疑似 100 倍）；跨表 symbol 已有 `symbol_boundary_health` | 尚未接入 `/api/data/status` 定时快照；ETF 日K vs 分钟聚合未单独跑真实分区 |
| D19 | 未开工 | ext 快照已有 `as_of` 字段，但缺少版本目录、失败保留旧版本与 stale 标记 | 源失败时仍可能静默覆盖 |
| D20 | 部分 | 本轮测试与文档已提交（`d319ece8`，后端 4778 passed）；`.15` 镜像自愈修复见 `scripts/ops/stockdb_mirror_deploy.md` | D11–D15/D19 完成后才能整体收口 |
| D21 | 未开工 | 无明确消费方，按边界不做 | 保持不做 |

### 已知限制（必须随代码一起看）

- `_assert_writer()` 是日/日 enriched 分区写入口的守卫，不是全仓 parquet 写锁；
  分钟回补、ext 写入、直接 `write_parquet` 的脚本仍可能绕过。
- live enriched 磁盘只保存 `ENRICHED_STORAGE_COLS`，不保存 MA/信号等展示列；
  进程重启后需重新计算，不能把 live 磁盘当作完整指标快照。
- `phase=auto` 的优先级是「canonical 有该日即 canonical 胜出」；live 只补 canonical
  尚未发布的日期。研究/回测必须显式走 canonical，不得依赖 auto。

## 0. 结论与边界

这次改造的目标不是“再加一个数据平台”，而是解决三件事：

1. 同一张 canonical 表有多个 writer，靠 `keep="last"` 决定胜负；
2. 盘中 live 数据会覆盖盘后正式数据；
3. 15 的 LGDB 更新时间和完整性不稳定，10 的读服务不应跟着抖动。

明确边界：

- **不引入 AxData 主平台。** 当前 AxData `0.1.4` 仍是 Alpha，core 只有 4 张表，`download/get` 仍是占位；只在未来有明确消费方时做 sidecar。
- **不把所有数据源物理搬进一个库。** “TSP 只面对一个数据源”落成 TSP 的单一逻辑入口，底层仍保留 fuyao、gtimg、LGDB、eltdx 等 adapter。
- **不迁目录、不改既有表名、不做全量历史重写。** 逻辑分层和新增 live 表可以，物理目录保持现状。
- **实时行情和 eltdx 事件是明确例外。** 它们留在 TSP，不进入批处理读模型。

当前已有的基础必须复用，不要重做：

- `backend/app/services/schema_registry.py`：schema、类型、列序、写入归一；
- `backend/app/services/data_health.py`：coverage / freshness / consistency；
- `backend/app/services/data_integrity.py`：品种回归检测；
- `docs/scripts/gen_data_dict.py`：从磁盘生成 26 张表字典；
- 15 侧 `sync_ready.json`、`manifest.txt`、`make_ready.py` 的 ready 驱动同步。

## 1. 架构决策

| ID | 决策 | 落地含义 |
|---|---|---|
| D1 | TSP 是唯一逻辑入口 | 业务代码只认逻辑数据集，不直接认物理表名；`DataGateway` 负责路由 |
| D2 | canonical / live 物理分层 | 盘中只写 `*_live`，盘后正式数据只写 canonical；禁止跨层覆盖 |
| D3 | 每张 canonical 表一个 owner | registry 登记 owner；repository 写入口拒绝非 owner 写入 |
| D4 | canonical 原子发布 | staging → schema/覆盖/对账校验 → 原子切换；失败保留旧版本 |
| D5 | 15 发布不可变快照 | 15 是 writer + snapshot publisher；10 是 last-good 读模型，不直读正在更新的 LevelDB |
| D6 | 按数据水位同步，不按固定时间 | `snapshot_id + max_date + rows + checksum` 驱动；没有新数据就 no-op |
| D7 | fallback 不回写 canonical | 源失败时保留旧 canonical 并标 stale；live/fallback 只写 live 或独立表 |
| D8 | 交易语义优先 | 研究/回测只读 canonical；盘中 UI 可读 live，但必须带 `phase/as_of/is_final` |
| D9 | AxData 只做可选 sidecar | 只接财务长历史、股本、分红、公告等缺口；不写 TSP canonical，不进 backend 运行时 |

## 2. 逻辑数据集与物理表

| 逻辑数据集 | canonical | live | canonical owner | 说明 |
|---|---|---|---|---|
| `stock.daily` | `kline_daily` | `kline_daily_live` | 日线管道 | 股票原始日K |
| `stock.daily_ext` | `kline_daily_ext` | 不单独建 | LGDB ext 回补 | 估值、换手、ST、`ref_close` |
| `stock.daily_enriched` | `kline_daily_enriched` | 盘中按需计算 | 日线管道 | 指标、连板、回测输入 |
| `etf.daily` | `kline_etf_daily` | `kline_etf_daily_live` | LGDB ETF 回补 | ETF/LOF 日K |
| `etf.daily_enriched` | `kline_etf_enriched` | 盘中按需计算 | ETF 派生管道 | ETF 指标 |
| `stock.minute` | `kline_minute` | `kline_minute_live` | LGDB 分钟回补 | 股票分钟 |
| `etf.minute` | `kline_etf_minute` | `kline_etf_minute_live` | LGDB 分钟回补 | ETF/LOF 分钟 |
| `index.daily` | `kline_index_daily` | 不单独建 | 指数管道 | 指数日K |
| `adj_factor` | `adj_factor` | 不单独建 | fuyao 同步 | 股票复权因子 |
| `adj_factor_etf` | `adj_factor_etf` | 不单独建 | ETF 复权派生 | 历史缺口保留 known-gap |
| `fund.nav` | `fund_nav` | 不单独建 | 净值采集 | 现有观察池 |
| `financials.*` | `financials/` | 不单独建 | 财务同步 | 只读已落盘结果 |
| `ext.concept` | `ext_data/ext_gn_ths` | 不单独建 | 单一快照 writer | 版本化，禁止静默退旧 |
| `ext.industry` | `ext_data/ext_hy_ths` | 不单独建 | 单一快照 writer | 版本化，禁止静默退旧 |
| `ext.limit_board` | `ext_data/ext_limit_board` | 不单独建 | eltdx 网关 | 事件数据，保留 raw 快照 |
| `realtime.quote` | 不落 canonical | 内存 + live | quote_service | 只服务盘中页面/监控 |

规则：

- `raw`、`ext`、`enriched` 不是三选一，而是不同字段层；需要时由 gateway 按 `(symbol, date)` 组合。
- `live` 与 canonical 是同一条事实的不同质量层，canonical 发布后 live 失效，不自动 merge。
- `ext` 快照表必须有 `as_of`/版本；源挂掉时保留旧版本但标 `stale=true`，不能静默退旧。

## 3. 待办清单

### P0 — 基线与契约

| ID | 任务 | 落点 | 验收 |
|---|---|---|---|
| D01 | 开工基线核验 | `git status`、`VERSION`、`/health`、`/api/data/status`、目标模块测试 | 记录实际版本/测试结果；工作区改动不被覆盖 |
| D02 | 扩展 schema registry 元数据 | `schema_registry.py` | 每表有 `layer/owner/write_semantics/dedup_key/coverage_denominator/known_gaps/point_in_time` |
| D03 | Repository 写者守卫 | `tickflow/repository.py`、写入口测试 | 非 owner 写 canonical 直接拒绝；并发写同一分区有锁/租约 |
| D04 | 建立 DataCatalog | 新服务模块（放在 `backend/app/services/`） | 逻辑数据集 → canonical/live/owner/phase 策略可查询；不复制 schema 定义 |

### P0 — live / canonical 分层

| ID | 任务 | 落点 | 验收 |
|---|---|---|---|
| D05 | 新增 live 表与契约 | `kline_daily_live`、`kline_etf_daily_live`、`kline_minute_live`、`kline_etf_minute_live` | 表可创建、schema 与 canonical 对齐、测试覆盖空表/写入 |
| D06 | 盘中写入改道 | `quote_service.py`、`intraday_persist.py` | 盘中不再写 `kline_daily`/`kline_etf_daily`/`kline_minute` canonical |
| D07 | canonical writer 收口 | `daily_pipeline`、LGDB 回补脚本、指数管道 | 每张 canonical 表只有一个 owner；`gtimg_agg` 不再进 canonical ETF 日K |
| D08 | enriched 只从 canonical 派生 | `daily_pipeline`、ETF 派生、读侧 | 盘中不写 enriched canonical；页面需要实时指标时从 live 计算或显式读 live |
| D09 | 读接口 phase 解析 | `api/kline.py`、`DataGateway` | 支持 `auto/canonical/live`；响应含 `source/as_of/phase/is_final/quality_flags` |
| D10 | 研究/回测强制 canonical | 策略、回测、因子服务 | live 数据不能被当作收盘事实；缺失时返回明确不可用 |

### P1 — 15/10 快照读模型

| ID | 任务 | 落点 | 验收 |
|---|---|---|---|
| D11 | manifest 增加每表水位 | `scripts/ops/stockdb_mirror/` | `snapshot_id`、`max_date`、`rows`、`sha256`、`published_at` 可按数据集读取 |
| D12 | 10 侧改持续 watcher | `nas_daily_sync.sh` 或新 watcher | 不再“等今天 ready，6 小时超时”；snapshot 未变 no-op；新 snapshot 才导入 |
| D13 | 物化器原子发布 | NAS 读模型目录/服务 | staging → 校验 → 原子切换 `current`；失败保留旧版本并告警 |
| D14 | 双跑对比后切读 | TSP LGDB adapter / gateway | 与现有 NAS stockdb 对账通过后再切；保留回滚路径 |
| D15 | LGDB 旁路表边界 | gateway / LGDB adapter | 行情部分走读模型；净值、板块、情绪、龙虎榜、两融仍走 LGDB，不假装物理单源 |

### P1 — 生命周期与质量

| ID | 任务 | 落点 | 验收 |
|---|---|---|---|
| D16 | live 生命周期任务 | 新 retention job | live 热保留 5 个交易日，归档 30 天；canonical 永久；不自动 merge live→canonical |
| D17 | freshness/stale 状态 | `data_health.py`、`/api/data/status` | 按交易日历和数据集频率区分 `fresh/late/stale/no_update_expected` |
| D18 | 覆盖/勾稽检查 | `data_integrity.py`、`data_health.py` | 日K vs 分钟末根、ETF 日K vs 分钟聚合、跨表 symbol、成交量/金额单位可检查 |
| D19 | ext 快照版本化 | `ext_data` 写入与读取 | `as_of`/版本可追溯；源失败时旧版本标 stale，不静默覆盖 |
| D20 | 测试与文档收口 | `backend/tests`、`docs/` | 单写者、phase 解析、快照失败、回滚、PIT 测试通过；字典和 known-gaps 更新 |

### P2 — 可选扩展

| ID | 任务 | 前置条件 | 验收 |
|---|---|---|---|
| D21 | AxData sidecar 评估 | 出现明确消费方 | 只接财务长历史/股本/分红/公告；独立进程；不写 TSP canonical；不污染 backend 依赖 |

## 4. 执行顺序

1. **D01–D04**：只做基线、registry、writer guard、catalog，不改历史数据。
2. **D05–D10**：先改股票/ETF 日K与分钟四条主链，完成 live/canonical 分层和读路由。
3. **D11–D15**：再改 15/10 快照读模型；先双跑，后切读，最后停 NAS stockdb 读服务。
4. **D16–D20**：补生命周期、freshness、勾稽、测试和文档。
5. **D21**：只有明确消费方时再做。

每完成一个 D 项，必须把实测命令、结果和剩余风险回写到本文件或对应交接文档。

## 5. 验证矩阵

最低验证：

- **单写者**：非 owner 写 canonical 被拒绝；同表并发写有锁测试。
- **分层**：盘中只写 live；canonical 发布后 live 不再影响查询；`auto` 正确切换。
- **快照**：manifest 缺文件、sha 不匹配、下载中断、构建失败、覆盖不足时都不切换 `current`；上一版可回滚。
- **数据质量**：coverage/freshness/consistency 能在真实分区上报出人为删除 10 个 symbol。
- **交易语义**：回测看不到当日未收盘数据；复权价不覆盖原始价；退市/停牌/占位不进入可交易分母。
- **回归**：受影响模块 pytest、Ruff、`git diff --check`；前端有契约变化时跑 `pnpm build`。

常用命令：

```bash
cd backend
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q

cd frontend
pnpm build
```

## 6. 红线

- 不直读正在更新的 LevelDB；只消费 15 发布的不可变快照。
- 不让 live、fallback、repair、gtimg 聚合直接写 canonical。
- 不把 live 自动 merge 进 canonical；canonical 发布后 live 直接失效。
- 不在没有 `tar czf` 备份、dry-run 和回滚路径时批量重写历史 Parquet。
- 不把 AxData 装进 backend 运行时，不让它成为同步链路关键路径。
- 不迁目录、不改既有表名、不做全量历史 schema 重写。
- 不用 `pct_chg` 反推 ETF 复权因子。
- 不让 `known-gaps.yaml` 把新事故自动降级为绿色。
- 不覆盖工作区已有改动；涉及文件删除/覆盖/迁移时必须 fail-closed。

## 7. 新会话开工清单

1. 读本文件 + `docs/data-contract-health-handoff-2026-11-06.md` + `docs/todo-priority-2026-11-06.md`。
2. `git status --short`，确认没有未预期改动；不要用 `reset/checkout/stash drop` 清理。
3. `cat VERSION`，记录基线；确认当前服务 `/health` 和 `/api/data/status`。
4. 先做 D01–D04，不碰数据目录；涉及数据写入时先备份并 dry-run。
5. 每完成一项，补测试和文档，不把“代码写完”当成完成。

## 8. 本轮验证记录（2026-11-07）

```bash
cd backend
env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet \
  --with pytest --with pytest-asyncio python -m pytest tests -q
# 4778 passed, 8 skipped, 1 xfailed in 205.81s
```

- `git diff --check`：通过（无空白错误）。
- Ruff `--select F,E9`：只剩既有告警（`compute_enriched_single`/`_date`/`seg_total`/
  `load_state`/`preferences`/`uuid`/未使用 `e`），本轮未新增 F/E9 错误。
- 未跑前端 `pnpm build`：本轮只新增日K响应字段与查询参数，未改前端类型/组件。
- 未重启 `com.tickflow.tsp`，因此没有把 `/health` 或真实盘中链路当作已验证；
  上线前仍需重启并观察一轮盘中 live 写入/盘后 canonical 切换。
