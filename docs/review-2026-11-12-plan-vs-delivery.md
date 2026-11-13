# 方案 × 成果 对照审核稿（2026-11-12）

> 这份稿子只做一件事：把**审核报告里的方案原文**与**今天盘上/代码里的实际状态**并排放，
> 让审核者一眼看出哪条做到了、哪条没做到、哪条做的和方案不一样。
>
> 对照的「方案」有两份来源，都写死在文里，不靠回忆：
> - `../audit-2026-11-11-tsp-axdata.md` §5 分阶段路线图、§6 十二个量化判据（在 tsp 仓库外）
> - `handoff-2026-11-12-architecture.md` §3 已完成清单、§4 未做清单、§6 硬约束
>
> 仓库：`/Users/admin/projects/tsp`　`HEAD`：`b3274fe5`　基线：`78def8bc`（v0.3.34）
> axdata：`/Users/admin/projects/axdata`　`HEAD`：`72466a8`
> 数字口径：**除标注外，全部于 2026-11-12 当天从盘上 parquet / 日志 / 代码重新实测**，
> 不复用任何早前会话的结论。

---

## 0. 一页结论

**方向一致，阶段 0 收尾 + 阶段 1 已交付，阶段 2~5 未开始。** 十二个量化判据里
**6 项达标、2 项部分达标、4 项未达标** —— 其中 2 项未达标是阶段 2 的全部内容（未开工），
1 项被一条配置问题破坏（需人工处置），1 项是运维噪声（WARN 量）。

三条最值得先看的判断：

1. **「不动上游」这条硬约束守住了。** 本轮新增的 `app/core_rules/` 是全新目录；
   对上游文件只有两处**转发式**改动（`minute_normalizer.py`、`kline_sync.py` 各一行），
   都在既有 `core_patches` 登记范围内，`upgrade_surface.py` 仍 `OK`
   （73 官方改动 / 314 本地新增 / 73 已登记）。`kline_sync.py` 的**写路径一字未动**。
2. **阶段 1 的目标是「一个权威 + 被测试钉住的副本」，不是「物理上只剩一份」。**
   这是对方案的**主动收窄**，理由见 §4.5：删副本要改上游文件，代价是升级冲突；
   钉副本只需要一个测试文件，代价为零。今天 6 份分钟列清单里 4 份被钉住，
   第 5 份（`custom/provider.py`）已登记但未钉，第 6 份是权威本身。
3. **四个数字没达标，但没有一个是「做错了」，全是「还没做」。** `part.parquet` 字面量
   仍是 150 行 / 52 文件（目标 ≤5）、`partition_parquets` 采用面仍是 6 个文件（目标 ≥40），
   这两项就是阶段 2 的全部内容；ETF 日K 缺 11-12 分区是 `preferences.json` 少了一个键；
   日 WARNING 8,361 条（目标 ≤3,000）里 55% 是同一个 AxData 快照超时，属运维项。

---

## 1. 对照表 A：路线图逐项

「方案」列是审核报告 §5 的原文要求（压缩后），「实际」列是今天的落点与证据。

### 阶段 0｜止血

| 项 | 方案要求 | 实际落点 | 验收证据 | 判定 |
|---|---|---|---|---|
| 0-1 | `repair_known_data` 改尽力而为 + 移到 `sync_daily` 之后 | `jobs/daily_pipeline.py:442` `repair_failures`，失败只 WARN 不进 `stage_errors` | 代码审阅；`result["repair_failures"]` 独立计数 | ✅ |
| 0-2 | 连续失败熔断（≥3 次停重试 + 升级告警），告警报「最近未就绪交易日」 | `services/pipeline_state.py:297` `RETRY_MAX_CONSECUTIVE_FAILURES=3`；`claim_escalation` 写 `retry_escalated_at`；`last_unready_trading_day` | `tests/test_pipeline_state.py`（尾部连续段、一次性告警、不含今天、周末跳过） | ✅ 代码/测试<br>⚠️ 未在真实故障中触发过（见 §5.6） |
| 0-2b | `record_attempt` 下沉，覆盖 4 条触发路径 | `daily_pipeline.py:1019` 在 `run_now` 末尾**唯一调用点**；`_run_tracked` 的 `on_result` 钩子已删 | `/api/pipeline/run` 与 `repair_daily` 都经 `run_now`（`api/pipeline.py:46`、`repair_daily.py:249`）；`tests/test_daily_pipeline_retry_target.py` 钉住 `state_day`/`trigger` 透传 | ✅ 4/4 |
| 0-3 | `_derive_bps` 真做除法 + 分批覆盖 | `plugins/axdata/provider.py:1219` 取 `stock_valuations_fuyao` 的 `pb_mrq` ÷ 行情快照 `last_price`，按 100 码分批（旧实现只取前 100 只，覆盖 1.7%） | `tests/test_axdata_bps.py` 7 条 | ✅ |
| 0-4 | **方案：写入端改落 `part.parquet`** | **改为读侧等价修复**：`pipeline_state.py:84/128/395` glob `part*.parquet` | `tests/test_partition_stream_naming.py` 9 条（含首写 stream-only 分区） | ⚠️ 与方案不同，理由见 §4.1 |
| 0-5 | `adj_factor_etf` 双写者分离，两者共用同一 `merge_adj_factor()` | 新增 `services/adj_factor_store.py` 作为唯一写入口（`SOURCE_RANK` 定信任序），三个写者全部改为调用它；`kline_sync.py` 的 `_merge_adj_factor_store` **未被修改**，只被调用 | `tests/test_adj_factor_store.py` 15 条（顺序无关、窄写者不删列、未知来源最低信任、守卫拒绝非 owner） | ✅ 且比方案更彻底 |
| 0-6 | `enriched_rows_for` 改用 `partition_parquets` **且读失败抛错** | 改用 glob `part*.parquet`；**读失败返回 0 而非抛错** | `tests/test_partition_stream_naming.py::test_partition_dates_includes_stream_only_day` | ⚠️ 故意偏离，理由见 §4.2 |
| 0-7 | `known-gaps` 强制写 `until`，`kind` 必填 | `services/known_gaps.py:72` `gap_effective_until`（无 `until` 退到 `review_by`，两者都无只覆盖 `since` 当天并 WARN） | 11 条登记里 **10 条有上界**；唯一无上界的 `stock-ext-lof-boundary` 是 `status: closed` | ✅ |
| P1-2 | ETF 起点改缺口驱动 | `daily_pipeline.py:189` `_etf_daily_sync_start` | `tests/test_etf_daily_sync_start.py` 6 条 | ✅ |

### 阶段 1｜把契约变成代码

| 方案要求 | 实际落点 | 验收证据 | 判定 |
|---|---|---|---|
| 新建 `app/core_rules/`（无 `app.*` 依赖，插件可导入）：`schema` / `ref_price` / `price_limits` / `units` | 4 个模块 + `__init__`（刻意不 eager import），共 791 行 | `test_contract_core_rules_has_no_app_dependency`（正则扫 `app.*` 导入）、`test_contract_core_rules_init_is_lazy`（AST 扫 eager import） | ✅ |
| 三处分钟清单统一到 `MINUTE_COLS` | `mapping.MINUTE_OUT_COLS`、`minute_normalizer.CANONICAL_MINUTE_COLS`、`kline_sync._MINUTE_CANONICAL_COLUMNS` 全部指向权威；**另发现第 5 份** `stocksdk/provider._MINUTE_CANONICAL`（自己抄了 8 列无 `source`）一并改掉 | 4 条 `test_contract_*_cols` 逐字相等 | ✅ |
| 删掉下游两次手工补 `source` | `intraday_persist.py` 补列已删；`minute_normalizer` 末尾 `select` 保留（它是列裁剪，不是补 null） | **关键判据**：删补列后 `test_minute_provider_stream.py` 仍通过 —— 说明 `source` 真的在 provider 出口落成实体列 | ✅ |
| 4 份 `ref_price` 收敛到 1 份 | `core_rules.ref_price` 是唯一实现；`mapping.ref_price`、`tdxquant/_ref_price`、`fuyao/_ref_price` 改为转发 | `test_contract_ref_price_matches_upstream`、`test_contract_ex_rights_ref_price_half_up` | ⚠️ 见 §4.3（上游 `price_limits.py` 与回填脚本未动） |
| 出口断言：`daily_from_rows` / `minute_from_rows` 返回前校验列集 | **未做**。改为用测试钉住出口列集（`test_contract_axdata_out_cols`） | 同上 | ⚠️ 见 §4.4 |
| `tests/test_contract_*.py` 四条新测试全绿 | 实际 26 个 `def test_`，参数化展开 **50 个用例** | 本轮复跑：与其余 9 个测试文件合计 **170 项全绿** | ✅ |

### 阶段 2~5

| 阶段 | 方案要求 | 实际 | 判定 |
|---|---|---|---|
| 2 | `repository.read_table()` + CI 禁令；94 处字面量 / 43 文件收敛 | 未开始 | ⬜ 未开工 |
| 3 | `compute_readiness` 由分区扫描推导；`minute_rows` 语义分离 | 未开始 | ⬜ 未开工 |
| 4 | axdata 口径归属盘点 → 按包拆分 | 未开始（本轮只动了 axdata 的 `fund_etf_dividend` 一条链路） | ⬜ 未开工 |
| 5 | `schema_audit` stream-only 检查、日志聚合 | 未开始 | ⬜ 未开工 |

---

## 2. 对照表 B：十二个量化判据

审核报告 §6 的原话是「整改是否成功，不看问题清单是否清空，看这 12 个数字」。
下表第三列是**今天现测**，第四列是判定。

| # | 指标 | 目标 | 今日实测 | 判定 |
|---|---|---|---|---|
| 1 | 连续失败轮次上限 | ≤3 | 常量 =3；11-12 夜间实际记了 **4 轮** `core_ready=false`（01:09 / 03:16 / 05:14 / 07:11），19:00 那轮成功、20:00 retry 记「已就绪, 跳过」 | ✅ 配置达标<br>⚠️ 4 轮是**修复前的代码**跑出来的（见 §5.6） |
| 2 | 单日数据晚入库天数 | 0 | 股票/指数/分钟：11-12 数据 11-12 19:08 入库（0 天）。**ETF 日K：11-12 分区不存在**，停在 11-11 | ❌ 见 §5.1 |
| 3 | 写 `pipeline_state` 的触发路径 | 4/4 | 4/4（cron / retry / `/api/pipeline/run` / `repair_daily` 全走 `run_now`） | ✅ |
| 4 | 无 `until` 的 known-gaps | 0/11 | 10/11 有 `until` 或 `review_by`；第 11 条 `stock-ext-lof-boundary` 已 `closed` | ✅ |
| 5 | 含 `part.parquet` 字面量的站点 | ≤5 | **150 行 / 52 文件**（其中带引号的字面量 94 行 / 43 文件） | ❌ 阶段 2 内容 |
| 6 | `partition_parquets` 采用文件数 | ≥40 | **6**（`tickflow/repository.py`、`api/ext_data.py`、`factors/ext_factors.py`、`plugins/axdata/provider.py`、`services/daily_partition_audit.py`、`tests/test_partition_stream_naming.py`） | ❌ 阶段 2 内容 |
| 7 | 分钟列契约版本数 | 1 | 权威 1 份 + 副本 5 份，其中 **4 份被测试钉住**、1 份（`data_providers/custom/provider.py:49`）已登记未钉 | ⚠️ 部分达标，见 §4.5 |
| 8 | `ref_price` 实现数 | 1 | 权威 1 份；上游 `app/price_limits.py` 本轮零改动（已有实现由 9 条测试 + 本轮对拍钉住）；`scripts/ops/backfill_ext_ref_close.py` 的 `with_ref_close` 未收敛且无测试 | ⚠️ 见 §4.3 |
| 9 | 插件导入 `core_rules` 的模块数 | 4 | **4**（axdata/mapping、fuyao/provider、tdxquant/provider、stocksdk/provider） | ✅ |
| 10 | 管道单次耗时 | ≤15 分钟 | **8 分钟**（19:00:00 → 19:08:00；基线 69 分钟） | ✅ |
| 11 | `pipeline_state` 与分区一致性 | 一致 | `core_ready=true`、`ext_ready=true`、`missing=[]`、`updated_at=19:08:00`，与盘上分区一致 | ✅ |
| 12 | 日 WARNING 总量 | ≤3,000 | **9,216 总计 / 8,361 剔除 pytest 噪声**（基线 39,681） | ❌ 见 §5.3 |

合计：**6 项达标**（1/3/4/9/10/11）、**2 项部分达标**（7/8）、**4 项未达标**
（2 配置破坏、5/6 属阶段 2 未开工、12 运维噪声）。

---

## 3. 对照表 C：计划外新增 —— ETF 复权因子历史

这一项**不在**审核报告路线图里，是本轮为修「`adj_factor_etf` 盘上只有 2026 年起」
而新做的。列在这里是因为它改动面跨两个仓库，审核时需要单独看。

### 3.1 为什么做

ETF 复权因子此前只有两个来源，都不够：`adj_factor`（扶摇 dump）明确「只含股票，
不含 ETF/LOF/REIT」；TSP 侧从 `kline_etf_daily_ext.pre_close` 反推，而该列 2024 年
之前 100% 为空。结果是盘上 267 行 provider 值全部落在 2026-07 之后，2014–2025 空白。

### 3.2 做了什么

axdata 侧新增 `fund_etf_dividend` 表（新浪 `hfq.js` 的累计分红 `u` + 累计份额折算
`s`），TSP 侧新增 `services/etf_adj_factor_from_events.py` 把事件换算成 `ex_factor`，
作为 `etf_adj_factor_derive` 的第三条来源接入（与 ext 反推同级 `derived`）。

### 3.3 实测（今天从 parquet 重跑，非引用）

| 项 | 数值 |
|---|---|
| 事件表规模 | 2,715 行 / 468 只基金 / 2005-08-15 → 2026-11-11 |
| 去重复状态行后 | 2,714 行（唯一一行：`510500.SH` 2022-08-26） |
| 过合理性守卫的事件因子 | **2,409 行 / 446 只** / 2005-08-15 → 2026-11-11 |
| 与权威 provider 对打 | **196 / 267 命中**，相对误差 p50 **0.00607%**、p95 0.04834%、max 0.07491%，**>0.1% 的 0 条** |
| 未命中的 71 条 | 全部是公募 REITs：`160`×1、`180`×25、`508`×45（新浪不为它们发布 hfq.js，HTTP 404）—— ETF 侧 0 失配 |
| 合并后（dry-run） | **2,509 行 / 540 只**，对比盘上现状 303 行 / 223 只 |
| 覆盖增益 | 隔夜跳变 >15% 的 250 只 ETF 里，本表覆盖 212 只（84.8%），axdata `adj_factor` 只覆盖 160 只（64.0%） |

### 3.4 三个口径陷阱（都写进了代码注释与测试）

1. **分红必须先减、再按折算比例缩放**：`ref = (前收 − Δu) × s_前 / s_当`。
   写成 `前收 × s_前/s_当 − Δu` 会让分红逃过缩放。全表只有 6 条事件同时含两种通道，
   唯一受影响的 ETF 是 `159922.SZ` 2024-12-02，正确参考价 2.411920、错式 2.334400，
   **因子差 3.2%**。这个错在「provider 对打」里完全看不见（provider 覆盖 2026-07 起）。
2. **首条事件必须从基线起算**：新浪在 hfq.js 末尾下发 `1900-01-01, s=1, u=0` 哨兵行，
   解析器按日期丢掉它，于是每只基金第一条事件没有前一行。不补基线时，
   267 条权威行**少命中 52 条**，纯拆分基金（如 `159558.SZ` 2026-07-09 的 3:1）整只消失。
3. **重复状态行必须去重**：`(s,u)` 与上一行相同即非新事件。`510500.SH` 2022-08-26
   与 08-29 挂着同一个 `s=0.321081`，朴素差分会造出一条 **+14.3% 的假因子**，
   而 14.3% 落在正常拆分区间内，任何阈值都拦不住。

### 3.5 尚未生效

`--apply` **还没跑**。原因是 AxData 服务未重启，仍报
`Unknown AxData table 'fund_etf_dividend'`（19:45 的 derive 日志原文：
`事件源（AxData）: 不可用 —— AxDataClientError: AxData 请求失败 (HTTP 404, /v1/query)`）。
所以盘上 `adj_factor_etf/all.parquet` 仍是 303 行 / 223 只，19:45 那次运行
「合并后 303 行，0 只因子变化」。**代码已就绪、数据未落地** —— 重启 AxData 后
跑一次 `etf_adj_factor_daily.sh` 即生效。

---

## 4. 与方案不一致的地方（逐条说明为什么）

审核时最该看的就是这一节。**没有一条是悄悄改的**，每条都在代码注释或台账里留了理由。

### 4.1 0-4 分区命名：改读侧，不改写侧（方案原定改写侧）

方案要求「写入端改落 `part.parquet`」。实际改为「读侧 glob `part*.parquet`」。

理由：`kline_sync.py` 是自基线 `78def8bc` 以来上游**唯一**改过的后端文件
（上游加了 `scan_daily_parquet` 的 import）。在它上面加改动，等于把升级时唯一的一处
冲突变成两处，且新冲突落在写路径上 —— 这与「不动官方功能，方便后续升级」直接冲突。
读侧的等价修复落在本地独占模块 `pipeline_state.py` 里，代价是「其余 149 处字面量读点
仍未容忍流式命名」，这部分转由阶段 2 统一收敛。

### 4.2 0-6 `enriched_rows_for` 读失败返回 0 而非抛错（方案要求抛错）

理由：这个函数服务于**就绪判定**。抛错会让整条 `pipeline_state` 记录失败，
就绪判定从「数据没到」退化成「判定本身崩了」，重试逻辑失去依据 —— 这正是 11-10
那一夜的形态。返回 0 的语义是「读不到 = 当作没有」，fail-closed 且可重试。

### 4.3 `ref_price` 没有收敛到「1 份」

物理上仍有 3 处可执行实现：

| 位置 | 状态 |
|---|---|
| `app/core_rules/ref_price.py` | 唯一权威（`exchange_ref_close` / `polars_exchange_ref_close` / `ex_rights_ref_price` / `add_ref_close`） |
| `app/price_limits.py` | **上游文件，本轮未改**（`78def8bc..HEAD` 对它零提交；`exchange_ref_close`/`polars_exchange_ref_close`/`add_ref_close` 是 11-06 升级 `e0d59133` 时加的，已登记 `upgrade-manifest.yaml:287`，`tests/test_price_limits_ref_close.py` 9 条钉住）；本轮由 `test_contract_ref_price_matches_upstream` 逐值对拍 |
| `scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` | 回填脚本，做的是「给 ext 分区补 `ref_close` 列」，与上面的函数不是同一件事，但确实自带一份实现；**未收敛、也没有任何测试钉住**（`scripts/` 是本地目录，不需要登记 `core_patches`） |

`price_limits.py` 是上游文件，改它要付升级冲突代价，所以选择「钉住」。脚本那份是
一次性回填工具，收敛收益低、优先级排在阶段 2 之后。**这是本轮唯一一处「方案要求 1、
实际 3、且第 3 处没有任何测试钉住」的地方**，审核时请重点看。

### 4.4 出口断言改为测试钉住

方案要求 `daily_from_rows` / `minute_from_rows` 返回前做列集断言（运行时校验）。
实际改为测试期校验。理由：运行时断言在热路径上（每分钟全市场），失败即抛错会把
「某只标的字段缺失」升级成「整批落盘失败」；而契约漂移是**开发期**问题，
测试就能在合并前拦住。真正的出口保证由「`source` 在 provider 出口落成实体列」
那条关键判据承担。

### 4.5 阶段 1 的目标被主动收窄

方案原话是「让复制在物理上不可能」。实际达成的是「一个权威 + 若干被测试钉住的副本」。
理由同上：副本大多长在上游文件里。今天的状态是 6 份分钟列清单（1 权威 + 5 副本），
**4 份被钉住**，第 5 份 `data_providers/custom/provider.py:49` 已在
`upgrade-manifest.yaml:171` 登记为 `L3` patch point，但没有测试钉它。
这处遗漏是**已知的、可枚举的**，不是没发现。

### 4.6 两处已修正的实质错误（本轮自查发现并提交）

| 仓库 | 提交 | 错在哪 | 为什么必须改 |
|---|---|---|---|
| axdata | `72466a8` | 参考价写成 `前收 × s_前/s_当 − 分红` | 分红逃过缩放，`159922.SZ` 2024-12-02 因子差 3.2%；且该错在 provider 对打里不可见 |
| tsp | `b3274fe5` | `stocksdk/provider.py` 自己抄了一份 8 列分钟清单（无 `source`） | 与 2026-11-09「全分区 `source` 为空」同源；改它不增加升级面（本地新增模块） |

---

## 5. 现场发现的运行事实（需要人工处置）

以下六条是今天实测到的、**代码改不了或本轮不该改**的问题。前两条需要人工动手，
后四条是记录（含一条被证伪的旧结论）。

### 5.1 `kline_etf_daily` 缺 2026-11-12 分区 —— 配置被测试写坏

盘上现状：`kline_etf_daily` 5457 个分区，最后一个 `date=2026-11-11`；
`kline_etf_daily_ext` 已到 `date=2026-11-12`（2,258 行）。
19:00 的日志里只有指数分支（`index/etf daily synced: 1..6/6 chunks`，599 只），
**完全没有 ETF 分支的输出**。

根因已定位到配置：`data/user_data/preferences.json` 只有 78 字节、两个键
（`realtime_data_provider`、`realtime_quotes_enabled`），**没有 `pipeline_pull_etf`**；
`preferences.get_pipeline_pull_etf()` 默认 `False`（`tests/test_pipeline_pull_types.py`
明确把 `False` 钉成契约，理由是「标的多，首次较慢」）。所以 `daily_pipeline.py:679`
的 `if pull_etf:` 整段被跳过。

同一晚 06:00 的 retry **跑过**这段（日志 267→805 行：`ETF 维表补回基金码段 487 只`、
`etf coverage audit begin: 5457 个受影响分区已基线`、大量
`ETF daily synced (custom axdata): +N rows` 从 2004 一路补到 2026，07:11:41 结束），
说明当时这个开关是开的。

**未解释的部分（2026-11-12 23:20 已闭环）**：文件在 18:25:53 被改成 78 字节。
`preferences.save()` 是 merge-write（`load()` → `current.update(updates)`）不会删键；
18:25 前后日志里没有任何 settings 写入记录；也不存在「恢复出厂」端点。
两份备份（`preferences.json.from-nas` 18 键、`.bak-20261019-...` 16 键）
都含 `"pipeline_pull_etf": true`。

**根因：是测试写坏的，不是业务代码，也不是人工误操作。** 完整链条已复现：

1. `tests/test_quote_demand.py::test_partial_quotes_merge_both_raw_and_enriched_instead_of_replacing`
   第 120 行 `del service._process_full_market_records` 删的是 `market` fixture 刚 patch
   上去的**实例属性**，不是类方法；
2. 该用例结束时 `monkeypatch.undo()` 逆序 `delattr(service, "_process_full_market_records")`
   抛 `AttributeError`，**undo 循环半途中断**（这也是它一直显示为 ERROR 而不是 FAILED 的原因）；
3. 同一 fixture 更早 patch 的 `preferences.load`（第 19 行，返回
   `{"realtime_data_provider": "tickflow"}`）因此**没有被还原**，泄漏进后续测试文件；
4. 同一次 pytest 进程里跑到 `test_quote_service_boot_check.py::test_logs_and_does_not_start_when_tier_disallows`：
   它只 patch 了 `get_realtime_quotes_enabled`、**没 patch `save`**，档位为 none 时
   `boot_check()` 走 `_save_enabled(False)` → 真实 `preferences.save()`
   → `current = load()` 拿到上一步泄漏的假字典 → 合并 `realtime_quotes_enabled: False`
   → `atomic_write_text` 整体覆盖真实文件。**结果正是 78 字节两个键。**

复现命令与证据（2026-11-12 23:15，用 `atomic_write_text` 探针抓到写盘瞬间
`preferences.load` 的身份是 `<function market.<locals>.<lambda>>`）：

```bash
cd backend && cp ../data/user_data/preferences.json /tmp/keep.json
PYTHONPATH=. /tmp/pyenv/bin/python -m pytest \
  tests/test_quote_demand.py tests/test_quote_service_boot_check.py -q -p no:randomly
stat -c '%s' ../data/user_data/preferences.json   # 78，且 pipeline_pull_etf 消失
```

**为什么 18:25 那晚没有日志**：这条路径完全不经过 HTTP、不经过 `settings` 端点、
不写 `backend.log`，只留一个 `os.replace` 的 inode 变化 —— 与现场观测完全吻合
（inode 变了、日志 0 行、两份备份都还有该键）。

**为什么它后来不总是复现**：泄漏依赖「同一次 pytest 进程里先跑 `test_quote_demand.py`
再跑 boot_check」。单跑任一文件都不复现 —— 这正是前一轮用 26 个单文件 canary
测不出来的原因。

**已加的护栏（本地新增 `backend/tests/conftest.py`，上游基线 `78def8bc` 无此文件，
零冲突面）**：把测试进程的 preferences 落盘目标重定向到临时目录（显式设了
`DATA_DIR=tmp_path` 的用例仍走自己的隔离），外加逐用例指纹校验，真实文件被改写
直接判 FAIL；并逐用例还原 `preferences` 的 `load`/`save`/`atomic_write_text`，
把泄漏的影响面收敛到出事的那一个用例。

验证：466 个测试文件分片跑完（6 片），真实 `preferences.json` 全程 107 字节未变；
而护栏前同一组用例必坏。上游那两个测试文件的写法问题**没有改**（按「不动上游」
原则），登记在 `docs/known-gaps.yaml` 的 `test-prefs-isolation-2026-11-12`。

### 5.2 AxData 服务需要重启才能暴露 `fund_etf_dividend`

表已落盘（`axdata/data/core/fund_etf_dividend.parquet`，2,715 行），但服务端的
已知表清单是启动时加载的，19:45 仍报 `Unknown AxData table 'fund_etf_dividend'`。
不重启，ETF 因子历史就只能停在 dry-run。

### 5.3 日 WARNING 8,361 条，55% 是同一个快照超时

| 来源 | 条数 | 其中 |
|---|---:|---|
| `app.plugins.axdata.provider` | 4,604 | **3,649 是 `AxData 请求超时`**，其中 3,515 是 `tencent_realtime_snapshot`（10s 超时） |
| `app.services.strategy_cache` | 1,165 | 测试写入触发的缓存失效，非生产噪声 |
| `app.services.kline_sync` | 385 | |
| `app.services.preferences` | 382 | `minute_data_provider='axdata' 不在可用列表 ['tickflow']` 回退提示 |
| 其余 | 1,825 | |

基线 39,681 → 今天 8,361（-79%），但离 3,000 还差 2.8 倍。前两项各是一次运维动作
（调快照超时/批量、把 `minute_data_provider` 改回 `tickflow`）就能砍掉约 5,000 条，
**不属于本轮代码范围**，故未动。

### 5.4 一条被证伪的旧结论（记录以免再次误传）

早前会话曾判断「股票侧 `adj_factor` 自 2026-11-06 起死掉」。**今天实测证伪**：
`data/adj_factor/all.parquet` 有 57,944 行 / 5,453 只，`trade_date` 最大 **2026-11-12**
（当日 6 行，11-11 8 行、11-10 13 行，连续无洞）。
`无除权因子查询权限` 的报错来自 **TickFlow 回退路径**（Free 档能力集 7→2），
axdata 主路径正常。这条以后不要再当故障传。

### 5.5 已知未修（与审核报告 §5 三条 ext 缺陷同源）

`kline_etf_daily_ext/date=2026-11-12` 有 2,258 只，而 `kline_etf_daily` 最新日
（11-11）只有 2,182 只，**76 只是 ext-only**（`axdata:tdx` 64 行 + `axdata:tencent+lgdb` 12 行）。
这正是 `etf-daily-gap-todo-2026-11-10.md` T6.3 描述的现象，本轮未修。

### 5.6 熔断只在测试里验证过，还没在真实故障里触发过

11-12 夜间 `pipeline_state` 记了 4 轮 `core_ready=false`（01:09 / 03:16 / 05:14 / 07:11），
看起来像「熔断没生效」。实际原因是**那 4 轮跑的是修复前的代码**：熔断提交
`56fe6de7` 的时间是 **11-12 07:35:03**，而这 4 轮全部发生在 07:11 之前。
07:35 之后到现在，11-12 只跑过一次 19:00（一次成功），没有产生过第 4 轮未就绪。

所以判据 1 目前的状态是「配置与单测达标、真实触发未观测」。下一次真实故障时
应当能看到：第 3 轮后停手、只推一条 wb 告警、`retry_escalated_at` 落在状态文件里。

---

## 6. 阶段 1 的验证清单（可复核）

```bash
# 1. 升级面
cd /Users/admin/projects/tsp && python3 scripts/ops/upgrade_surface.py
# → 官方文件修改: 73  本地新增: 314  清单登记: 73  ...  OK

# 2. 契约与阶段 0/1 的测试（本轮复跑：170 项全绿）
cd backend && PYTHONPATH=. /tmp/pyenv/bin/python -m pytest \
  tests/test_contract_core_rules.py tests/test_axdata_bps.py \
  tests/test_adj_factor_store.py tests/test_etf_adj_factor_from_events.py \
  tests/test_etf_adj_factor_derive.py tests/test_collect_etf_adj_factor_contract.py \
  tests/test_partition_stream_naming.py tests/test_pipeline_state.py \
  tests/test_daily_pipeline_retry_target.py tests/test_etf_daily_sync_start.py -q

# 3. 关键判据：删掉下游补列后出口仍带 source
cd backend && PYTHONPATH=. /tmp/pyenv/bin/python -m pytest tests/test_minute_provider_stream.py -q

# 4. 契约权威未被绕过（插件侧）
grep -rln "core_rules" backend/app/plugins | wc -l     # → 4
```

---

## 7. 下一步

阶段 2（读路径收敛）是唯一还能把判据 5/6 从「未达标」变「达标」的动作，也是本轮
最大的改动面：150 行字面量 / 52 文件 → `repository.read_table()` + CI 禁令。
建议按表推进（`kline_daily` 12 模块 → `kline_daily_enriched` 8 → `kline_minute` 6 → 其余），
每迁一张表加一条迁移前后对拍测试。

在此之前，建议先做两件 5 分钟的事：把 `pipeline_pull_etf` 补回 `preferences.json`
（并查清 18:25 那次改写），重启 AxData 服务后跑一次 `etf_adj_factor_daily.sh`
让 2,509 行因子真正落地。
