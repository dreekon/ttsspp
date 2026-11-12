# 交接：架构优化（阶段 0/1 已交付 → 阶段 2 起）（2026-11-12）

> 换会话先读 §0、§1、§4。上一份
> [`handoff-2026-11-07-v0.3.33.md`](archive/handoff-2026-11-07-v0.3.33.md) 已归档，状态过期，以本文和 `git log` 为准。
>
> 仓库：`/Users/admin/projects/tsp`　分支：`main`　`VERSION`：`v0.3.34`
> `HEAD`：`b3274fe5`（2026-11-12）　上游基线：`78def8bc`（tag `v0.3.34`）
> 整改依据：[`audit-2026-11-11-tsp-axdata.md`](../../audit-2026-11-11-tsp-axdata.md)（在 tsp 仓库**外**，与 `tsp/` 同级）
> **审核入口**：[`review-2026-11-12-plan-vs-delivery.md`](review-2026-11-12-plan-vs-delivery.md)
> —— 方案与成果的逐条对照，含十二个量化判据的今日实测值。先看这份再看本文。

## 0. 一句话状态

**阶段 0（止血）8/8 全部完成，阶段 1（契约变成代码）已交付，阶段 2~5 未开始。**
工作区干净，`upgrade_surface.py` 报 `OK`（73 官方改动 / 314 本地新增 / 73 已登记）。

十二个量化判据的今日实测：**6 达标 / 2 部分达标 / 4 未达标**。未达标的四项里，
两项是阶段 2 的全部内容（`part.parquet` 字面量 150 行/52 文件、`partition_parquets`
只 6 个文件），一项是 `preferences.json` 少了个键导致 ETF 日K 缺 11-12 分区，
一项是日 WARN 8,361 条（目标 3,000，其中 3,515 条是同一个 AxData 快照超时）。
**没有一项是「做错了」。**

## 1. 开工前必做（5 分钟）

```bash
cd /Users/admin/projects/tsp
git status                  # 应为干净；HEAD = b3274fe5
python3 scripts/ops/upgrade_surface.py    # 必须 OK，FAIL 不开始任何改动

cd backend
PYTHONPATH=. /tmp/pyenv/bin/python -m pytest \
  tests/test_contract_core_rules.py tests/test_pipeline_state.py -q
```

**两件人工事，5 分钟，优先级高于写代码**（详见 §5）：

1. `data/user_data/preferences.json` 补回 `"pipeline_pull_etf": true`
   —— 否则每晚 19:00 都不会同步 ETF 日K（11-12 的分区就是这么缺的）。
   顺手查清该文件 2026-11-12 18:25:53 被改成 78 字节的原因（目前未闭环）。
2. 重启 AxData 服务（`127.0.0.1:8666`），然后跑
   `bash scripts/ops/etf_adj_factor_daily.sh` —— 让已落盘的 2,715 条 ETF 除权事件
   真正换算成 2,509 行因子（现在服务端仍报 `Unknown AxData table 'fund_etf_dividend'`）。

## 2. 环境（沙箱里只有这一条能跑）

`backend/.venv` **不可用**（macOS 符号链接 + Mach-O `.so`，Linux 沙箱里加载失败）。
用预建虚拟环境：

```bash
/tmp/pyenv/bin/python --version     # 3.12，装了 polars / pytest / pyarrow / duckdb
cd /sessions/<session>/mnt/projects/tsp/backend && PYTHONPATH=. /tmp/pyenv/bin/python -m pytest tests/xxx.py -q
```

注意：**必须先 `cd backend` 再 `PYTHONPATH=.`**，否则 `ModuleNotFoundError: No module named 'app'`。
单次 `bash` 调用有 ~178 秒硬上限，全量测试要分片跑。

读 parquet 做核对时用 `polars` 或 `duckdb`。**跨分区读 ext 表必须 `union_by_name=true`**
（见 §6 的三代 schema 坑）。Grep/Glob 工具在这个仓库上比 `grep -r`/`find` 快一个数量级
（后者常 45–60 秒超时）。

## 3. 已完成，不要重做

| 项 | 落点 | 验收 |
|---|---|---|
| 0-1 历史修补后置 + try | `jobs/daily_pipeline.py:442` `repair_failures` | 失败只 WARN，不进 `stage_errors` |
| 0-2 连续失败熔断 | `services/pipeline_state.py:297` `RETRY_MAX_CONSECUTIVE_FAILURES=3` | 第 3 次后停手，`claim_escalation` 只推一次（**真实故障尚未触发过**，见 §5.4） |
| 0-2b 状态登记下沉 | `daily_pipeline.py:1019` 唯一调用点 | 4/4 路径覆盖；`_run_tracked` 的 `on_result` 已删 |
| 0-3 `_derive_bps` 真做除法 | `plugins/axdata/provider.py:1219` | `tests/test_axdata_bps.py` 7 条；顺带修掉「只取前 100 只」（覆盖 1.7%） |
| 0-4 分区首写漏读 | `pipeline_state.py:84/128/395` glob `part*.parquet` | **读侧修的**，`kline_sync.py` 写路径一字未动 |
| 0-5 `adj_factor_etf` 三写者 | 新增 `services/adj_factor_store.py`（唯一写入口，`SOURCE_RANK` 定信任序） | `tests/test_adj_factor_store.py` 15 条 |
| 0-6 `enriched_rows_for` | `pipeline_state.py:73` | 读失败返回 0 而非抛错（**与原方案不同**，故意的） |
| 0-7 known-gaps 截止日 | `services/known_gaps.py:72` `gap_effective_until` | 10/11 有上界，第 11 条已 closed |
| P1-2 ETF 起点缺口驱动 | `daily_pipeline.py:189` `_etf_daily_sync_start` | `tests/test_etf_daily_sync_start.py` 6 条 |
| 阶段 1 `core_rules/` | 新增 `app/core_rules/{schema,units,ref_price,price_limits}.py`（791 行，无 `app.*` 依赖） | `tests/test_contract_core_rules.py` 50 个用例 |
| 阶段 1 列清单收敛 | 4 份副本改指权威（含新发现的 `stocksdk/provider._MINUTE_CANONICAL`） | 4 条 `test_contract_*_cols` 逐字相等 |
| 阶段 1 `ref_price` 转发 | `mapping.ref_price` / `tdxquant._ref_price` / `fuyao._ref_price` | `test_contract_ref_price_matches_upstream` |
| ETF 因子历史（计划外） | axdata `fund_etf_dividend` 表 + `services/etf_adj_factor_from_events.py` | `test_etf_adj_factor_from_events.py` 19 条；196/267 provider 行复现，0 条 >0.1% |

各条的做法、与原方案的偏差、实测数字，见
[`secondary-development-changelog.md`](secondary-development-changelog.md) §50 / §51 / §52 / §53。

## 4. 没做的（按建议顺序）

### 4.1 阶段 2：读路径收敛（最大的一块，2~3 周）

今日实测：`backend/app` 下 **150 行 / 52 文件**含 `part.parquet` 字面量
（其中带引号的 94 行 / 43 文件）；`partition_parquets` 只有 **6 个文件**在用
（`tickflow/repository.py`、`api/ext_data.py`、`factors/ext_factors.py`、
`plugins/axdata/provider.py`、`services/daily_partition_audit.py`、
`tests/test_partition_stream_naming.py`）。覆盖率约 1.4%。

按文件数排的头部：`tickflow/repository.py` 16、`services/ext_data.py` 16、
`api/ext_data.py` 9、`services/index_sync.py` 6、`services/depth_service.py` 6。

做法：`repository.read_table(table, start, end, *, phase="auto", columns=None)` 内部走
`partition_parquets` + `data_catalog.phase_policy`；CI 加禁令（白名单：`repository.py`、
`plugins/`、`lgdb_*` 迁移期）；按表推进 `kline_daily`（12 模块）→ `kline_daily_enriched`（8）
→ `kline_minute`（6）→ 其余，每迁一张表加一条迁移前后对拍测试。

顺带收两个尾巴（都是本轮登记了但没钉的）：
`data_providers/custom/provider.py:49` `_MINUTE_COLUMN_ORDER` 加一条契约测试；
`scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` 收敛到 `core_rules.ref_price`。

### 4.2 阶段 3：管道状态由数据推导（1~2 周，可与阶段 2 并行）

`compute_readiness` 仍读 `result["universe_size"]` 自述值；`minute_rows` 仍是合并后
分区总行数（P1-3 放大约 9 倍）；`etf_start` 已改缺口驱动但单次批次上限还没加。
字段语义要拆开：`enriched_rows`（行数）/ `enriched_days`（目录计数）/ `minute_rows`（本轮写入）。

### 4.3 阶段 4：axdata 边界归位（3~4 周，独立于 TSP）

**执行顺序已改**：先做「口径归属盘点」（逐个 source 问：这里算的是原始数据还是口径？
该删的删），再按包拆分。`sources/` 仍有 26 文件 / 15,199 行，`adapters/` 127 文件 / 23,480 行。

### 4.4 阶段 5：持续项

`schema_audit.py` 还没有 stream-only 分区检查（0-4 残余风险的唯一廉价护栏）；
日志聚合也没有（判据 12 的 8,361 条里 3,515 条是同一个 AxData 快照超时）。

## 5. 现场发现（代码改不了，需人工处置）

### 5.1 `kline_etf_daily` 缺 2026-11-12 分区 —— 配置问题，未闭环

`kline_etf_daily` 5457 分区、末个 `date=2026-11-11`；`kline_etf_daily_ext` 已到 11-12（2,258 行）。
19:00 日志只有指数分支（`index/etf daily synced: 1..6/6 chunks`），ETF 分支整段无输出。

根因：`data/user_data/preferences.json` 只有 78 字节两个键，没有 `pipeline_pull_etf`；
`get_pipeline_pull_etf()` 默认 `False`（`tests/test_pipeline_pull_types.py` 把该默认值钉成契约），
于是 `daily_pipeline.py:679` 的 `if pull_etf:` 整段跳过。同一晚 06:00 的 retry 跑过这段
（2004→2026 全量回填，07:11:41 结束），说明当时开关是开的。

**未解释**：文件在 18:25:53 被改成 78 字节。`save()` 是 merge-write 不会删键；
18:25 前后无 settings 写入日志；无「恢复出厂」端点；两份备份都含 `pipeline_pull_etf: true`。

### 5.2 AxData 服务需重启才能暴露 `fund_etf_dividend`

表已落盘（2,715 行 / 468 只 / 2005-08-15 → 2026-11-11），但服务端已知表清单是启动时
加载的，19:45 仍报 `Unknown AxData table 'fund_etf_dividend'`。不重启，ETF 因子历史
只能停在 dry-run（盘上仍是 303 行 / 223 只）。

### 5.3 日 WARN 8,361 条（基线 39,681，-79%）

`app.plugins.axdata.provider` 4,604（其中 3,515 条是 `tencent_realtime_snapshot` 10s 超时）、
`strategy_cache` 1,165（测试触发）、`kline_sync` 385、`preferences` 382（
`minute_data_provider='axdata' 不在可用列表 ['tickflow']` 回退提示）。前两项各是一次
运维动作就能砍掉约 5,000 条。

### 5.4 熔断只在测试里验证过

11-12 夜间 4 轮 `core_ready=false`（01:09 / 03:16 / 05:14 / 07:11）全部发生在熔断提交
`56fe6de7`（07:35:03）**之前**，所以不能用它们判断熔断失效。下一次真实故障时应当看到：
第 3 轮后停手、只推一条告警、`retry_escalated_at` 落在状态文件里。

### 5.5 一条被证伪的旧结论

「股票侧 `adj_factor` 自 2026-11-06 起死掉」是**错的**。盘上 57,944 行 / 5,453 只，
`trade_date` 最大 **2026-11-12**（11-10 13 行、11-11 8 行、11-12 6 行，连续无洞）。
`无除权因子查询权限` / `能力集变化: 7 → 2` 是 **TickFlow 回退路径**的报错（Free 档），
axdata 主路径正常。不要再当故障传。

### 5.6 ETF ext 的 76 行 ext-only 仍未修

`kline_etf_daily_ext/date=2026-11-12` 2,258 只 vs `kline_etf_daily` 最新日 2,182 只，
76 只是 ext-only（`axdata:tdx` 64 行 + `axdata:tencent+lgdb` 12 行）。同
`etf-daily-gap-todo-2026-11-10.md` T6.3。

## 6. 硬约束：不动上游功能与结构

用户 2026-11-11 明确表态「我倾向于不动官方功能，方便后续升级官方最新版本」。
判断顺序：**能不能在本地独占模块里等价实现？能 → 不改官方文件；不能 → 才改，
且必须登记进 `docs/upgrade-manifest.yaml` 的 `core_patches`。**

为什么这不是洁癖：自 baseline `78def8bc` 以来上游只改过 2 个文件，其中
`backend/app/services/kline_sync.py` 是**唯一改过的后端文件**（加了
`scan_daily_parquet` 的 import），`git merge-tree` 显示全部冲突只有那一个 import 行。
在它上面打补丁 = 把升级时唯一的冲突变成两处，且落在写路径上。

**具体禁令**：

- 不为修 P0-2 去改 `kline_sync.py` 的写路径（已用读侧等价修复，见 §3 的 0-4）
- 不在上游文件上叠「顺手的小改」—— 这类隐性分叉最贵，清单说没事、合并时才发现
- 升级前先跑 `python3 scripts/ops/upgrade_surface.py`，**有 FAIL 不开始升级**
- `data/` 必须保持 `date=YYYY-MM-DD/` 分区，不引入 `year=`（`partition_layout.py`）

## 7. 文档地图（哪些该看、哪些已死）

**活文档**（`docs/` 根，会跟着代码改）：

- `review-2026-11-12-plan-vs-delivery.md` —— **审核入口**：方案 × 成果逐条对照
- `data-structure.md` / `data-dictionary.md` —— 表结构与列契约
- `upgrade-manifest.yaml` + `upgrade-playbook.md` —— 升级冲突面
- `known-gaps.yaml` —— 已知缺口登记（`kind` 必填、必须有 `until` 或 `review_by`）
- `secondary-development-changelog.md` —— 二开台账，§50 是 0-3、§51 是 0-5、
  §52 是阶段 1、**§53 是本轮对照审核稿的结论**
- `etf-daily-gap-todo-2026-11-10.md` / `etf-gap-execution-plan-2026-11-10.md` —— ETF 缺口

**已归档**（`docs/archive/`，只作证据，不代表今天的状态）：23 份。
`docs/archive/README.md` 逐份写了「是什么 / 为什么归档」。
其中 `data-remediation-plan-2026-11-05.md` 的 `R3`/`§8.1`/`§8.2` 和
`data-architecture-todo-2026-11-07.md` 的 `D16` 仍被源码注释按章节号引用，
所以是**归档不是删除**，别清理掉。

**报告**在 tsp 仓库**外**：`/Users/admin/projects/audit-2026-11-11-tsp-axdata.md`。
§5 是路线图，§6 是 12 个量化判据，§7 是「明确不建议做的事」（7 条，值得先读）。

## 8. 建议的第一个动作

1. 两件人工事（§5.1 / §5.2），5 分钟，比写代码优先；
2. 跑 §1 的三条基线确认起点是绿的；
3. 读报告 §7「明确不建议做的事」—— 尤其第 1 条（不要重写 `daily_pipeline.py`）
   和第 6 条（不要为了修 P0-2 改 `kline_sync.py` 写路径）。

然后进阶段 2：先把 `repository.read_table()` 建起来 + 加 CI 禁令（让数字停涨），
再按表迁移。别一上来就改 52 个文件。
