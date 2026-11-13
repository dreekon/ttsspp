# 完整优化方案 × 完成情况（2026-11-13 交接版）

> 这份文档是**自包含的**：换一个 agent / 换一个会话，只读这一份就能接着做。
> 上游依据是 `../audit-2026-11-11-tsp-axdata.md`（在 tsp 仓库外，与 `tsp/` 同级）
> 的 §5 路线图与 §6 十二个量化判据。
>
> 仓库：`/Users/admin/projects/tsp`　分支 `main`　HEAD `9c979807`
> 工作区有 **36 个未提交改动**（阶段 2 的全部成果，见 §5），必须先提交或 stash 再动手。

---

## 0. 一页结论

| 阶段 | 内容 | 状态 |
|---|---|---|
| 阶段 0｜止血 | 8 项，含熔断、状态登记、ETF 因子三写者收敛 | ✅ 8/8 |
| 阶段 1｜契约变成代码 | `core_rules/` 权威 + 5 份副本钉住 | ✅ |
| **阶段 2｜读路径收敛** | `table_reader` + AST CI 禁令 | ✅ **已交付，未提交** |
| 阶段 3｜管道状态由数据推导 | `compute_readiness` 仍读自述值 | ⬜ 未开始 |
| 阶段 4｜axdata 口径归属盘点 | 无任何产物 | ⬜ 未开始 |
| 阶段 5｜`schema_audit` + 日志聚合 | stream-only 已修；日志聚合没做 | 🟡 一半 |

十二判据：**7 达标 / 3 部分 / 2 未达**。

**本轮唯一一处数据写入**：`data/adj_factor_etf/all.parquet` 从 303 行 / 223 只
→ **2,509 行 / 540 只**（2005-08-15 → 2026-11-11）。**enriched 前复权价尚未重算**，
这是接手后第一件该做的事（§4.1）。

---

## 1. 判据逐项实测（2026-11-13）

| # | 指标 | 目标 | 实测 | 判定 |
|---|---|---|---|---|
| 1 | 连续失败轮次上限 | ≤3 | 常量 `RETRY_MAX_CONSECUTIVE_FAILURES=3`，**真实故障从未触发过** | ⚠️ 配置达标，未实战 |
| 2 | 单日数据晚入库天数 | 0 | `kline_etf_daily/date=2026-11-12` 已落盘；`pipeline_pull_etf=true` | ✅ |
| 3 | 写 `pipeline_state` 的触发路径 | 4/4 | 唯一调用点 `daily_pipeline.py:1290` | ✅ |
| 4 | 无 `until` 的 known-gaps | 0/11 | 11 条里 0 条无界未 closed | ✅ |
| 5 | 含 `part.parquet` 字面量的站点 | ≤5 | **可迁移的「`date=` 分区拼接」= 0 行 / 0 文件**（CI 基线 0/0）；带引号字面量 77 行 / 39 文件，绝大多数是单文件表与写路径，本就不该改 | ✅ 按真实口径 |
| 6 | `partition_parquets` 采用文件数 | ≥40 | **24**（`app/` 下 import `table_reader` 19 文件 ∪ 直接调 `partition_parquets` 14 文件） | ❌ **见 §3，这条指标本身有问题** |
| 7 | 分钟列契约版本数 | 1 | `data_providers/custom/provider.py:49` `_MINUTE_COLUMN_ORDER` 仍无测试钉住 | ⚠️ |
| 8 | `ref_price` 实现数 | 1 | 3 处；`scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` 无测试 | ⚠️ |
| 9 | 插件导入 `core_rules` 的模块数 | 4 | 4 | ✅ |
| 10 | 管道单次耗时 | ≤15 分钟 | 8 分钟（未重测，阶段 2 不在热路径） | ✅ |
| 11 | `pipeline_state` 与分区一致性 | 一致 | 一致 | ✅ |
| 12 | 日 WARNING 总量 | ≤3,000 | **9,516**（11-12 全天） | ❌ |

### 判据 12 的构成（11-12 按 logger）

| logger | 条数 | 性质 |
|---|---:|---|
| `app.plugins.axdata.provider` | 4,604 | 其中 **3,515 条是 `tencent_realtime_snapshot` 10s 超时** |
| `app.services.strategy_cache` | 1,875 | 测试写入触发的缓存失效，非生产噪声 |
| `app.services.kline_sync` | 392 | |
| `app.services.preferences` | 382 | 264 条 `minute_data_provider='axdata' 不在可用列表 ['tickflow']` |
| `app.services.minute_refresh` | 332 | |
| `app.strategy.custom_signals` | 296 | |
| `app.tickflow.repository` | 279 | |
| 其余 | ~1,356 | |

---

## 2. 已完成的（阶段 0 / 1 / 2）

### 2.1 阶段 0｜止血 8/8

| 项 | 落点 | 验收 |
|---|---|---|
| 0-1 历史修补后置 | `jobs/daily_pipeline.py:442` `repair_failures` | 失败只 WARN |
| 0-2 连续失败熔断 | `services/pipeline_state.py:297` | 第 3 次停手，`claim_escalation` 只推一次 |
| 0-2b 状态登记下沉 | `daily_pipeline.py:1019` | 4/4 路径覆盖 |
| 0-3 `_derive_bps` 真做除法 | `plugins/axdata/provider.py:1219` | `test_axdata_bps.py` 7 条 |
| 0-4 分区首写漏读 | `pipeline_state.py:84/128/395` glob `part*.parquet` | **读侧修**，`kline_sync` 写路径未动 |
| 0-5 `adj_factor_etf` 三写者 | 新增 `services/adj_factor_store.py`（唯一写入口 + `SOURCE_RANK`） | `test_adj_factor_store.py` 15 条 |
| 0-6 `enriched_rows_for` | `pipeline_state.py:73` | 读失败返回 0（**故意偏离方案**，调用方要布尔值） |
| 0-7 known-gaps 截止日 | `services/known_gaps.py:72` | 10/11 有界，第 11 条已 closed |

### 2.2 阶段 1｜契约变成代码

新增 `app/core_rules/{schema,units,ref_price,price_limits}.py`（791 行，零 `app.*` 依赖）。
4 份分钟列副本改指权威（含新发现的 `stocksdk/provider._MINUTE_CANONICAL`），
4 条 `test_contract_*_cols` 逐字相等；`ref_price` 三处转发。

### 2.3 阶段 2｜读路径收敛（本轮主体，**未提交**）

**核心修正**：原判据「`part.parquet` 字面量 150 行 / 52 文件降到 0」是错的。
`part.parquet` 有三种用途，只有第一种是 bug：

| 桶 | 判定 | 举例 |
|---|---|---|
| `date=` 分区拼接读 | ❌ 真 bug | `date=2026-11-12/part.parquet` 拼路径 |
| 单文件表落盘名 | ✅ 契约本身 | `financials/`、`ext_data/<id>/`、`fund_nav/`、`user_trades/` |
| 写路径 | ✅ 落盘契约 | `depth_service._persist`、`kline_sync._write_minute_partition` |

按真实口径重测，可迁移读点只有 **9 行 / 6 文件**，已全部迁完。

**交付物**：

1. `backend/app/services/table_reader.py`（新，本地独占，不碰上游）。两层导出：
   - 要数据：`read_table(table, start, end, *, phase, columns, data_dir)`
   - 要结构：`partition_files` / `has_data` / `partition_day_names` /
     `latest_available_day` / `recent_available_days`
2. `backend/tests/test_no_part_parquet_literals.py`（新，**AST 不是正则**）。
   判据：「同一表达式里既有 `date=` 又有 `part.parquet`」。变量展开到 3 层。
   写路径用 `(文件, 函数名)` 白名单 + 反向测试（函数改名即失败）。基线 **0/0**。
3. 9 处读点迁移：`depth_service` ×3、`regime_builder` ×2、`schema_audit`、
   `mining_schedule`、`remove_etf_from_daily`、`strategy/market_data`。
4. 顺带修 `table_reader` 自身缺陷：docstring 承诺支持未登记表（`depth5`），
   但内部 `get_schema()` 会抛 `KeyError`。改成 `TABLES.get()` + footer 探测。

**验证**：定向回归 **1228 passed / 2 skipped**；真实数据对拍逐项相等
（`enriched_date_set` 6508==6508、`_table_files` 6508==6508、
`mining_schedule` digest `9fba41c4a6a1` 逐字节相同、ext 4366==4366）；
`upgrade_surface.py` **OK**（77 官方 / 315 本地新增 / 77 登记 / 74 新增模块）。

**四个 `core_patches` 已登记**：`depth_service.py`、`mining_schedule.py`、
`strategy_cache.py`、`strategy/market_data.py`。

---

## 3. 没完成的

### 3.1 P0｜ETF 因子已落库，但 enriched 前复权价没重算 ⚠️ **最该先做**

**已完成**：`data/adj_factor_etf/all.parquet` 303 → **2,509 行 / 540 只**
（2005-08-15 → 2026-11-11），已有 303 行**一行未改**，净增 2,206 行，
无空值 / 无重复键 / 无 `ex_factor ≤ 0`。

怎么做到的：沙箱连不到主机 `127.0.0.1:8666`，但事件表**就在盘上**
（`axdata/data/core/fund_etf_dividend.parquet`，2,715 行 / 468 只）。写了个
只实现 `query_paged` 的本地 client 注入 `derive()`，绕开 HTTP。

**质量证据**：267 条 provider 行命中 196 条，相对误差中位 **0.0059%**、
p95 0.048%、最大 0.075%，**0 条 >0.1%**。未命中的 71 条全是 `180xxx`/`508xxx`
公募 REITs（新浪不为它们发布 hfq.js）。

**没做的**：`kline_etf_enriched` 仍是旧口径 —— 5,318 个分区、2004-12-20 起，
最新分区 mtime `2026-11-13 00:08`。新增的历史因子不会自动改变已落盘的
前复权价，**400 只标的历史前复权价目前是错的**。

重算入口：

```python
from app.indicators.pipeline import recompute_daily_symbols
recompute_daily_symbols(repo, "etf", start=date(2005,1,1), symbols=changed_symbols)
```

**为什么没跑完**：沙箱挂在网络盘上，`daily_repair_files("etf")` 要 glob + 逐个
校验 5,458 个分区文件（单是 `glob("date=*/*.parquet")` 就要 7.6s），单只 ETF
全历史跑超过 170s 被工具超时打断。**在主机上用 `backend/.venv` 跑会快一个数量级。**

安全说明：`EnrichedPublication` 是带心跳的认领 + 原子写，中途中断不会留脏锁
（已确认 `data/.matrix_generation_etf.json` 仍是 `"state":"ready"`）。

### 3.2 P1｜阶段 3 零进展

`compute_readiness` 仍读自述值：

- `services/pipeline_state.py:155` `universe = int(result.get("universe_size") or 0)`
- `services/pipeline_state.py:240` `"minute_rows": int(result.get("minute_rows") or 0)`

方案点名的「P1-3 放大约 9 倍」问题，一行没改。字段语义要拆开：
`enriched_rows`（行数）/ `enriched_days`（目录计数）/ `minute_rows`（本轮写入）。

**同族问题（建议并进阶段 3）**：`glob("date=*")` 数天数会把「建了目录但没落文件」
的空壳算成一天。实测 **24 个文件**，其中 **12 个还没接入 `table_reader`**：

| 处数 | 文件 |
|---:|---|
| 15 | `app/jobs/daily_pipeline.py` |
| 4 | `app/indicators/pipeline.py` |
| 2 | `intraday_persist.py`、`extend_history.py`、`data_integrity.py`、`backtest/matrix.py` |
| 1 | `mining_preflight.py`、`lgdb_backfill_lof_etf.py`、`kline_sync.py`、`integrity_check.py`、`backtest/factor.py`、`api/kline.py` |

它不会读到错数据，只会让「已同步天数」偏大。

### 3.3 P1｜阶段 4 零进展

`axdata/docs/` 下只有 `data-interface-inventory.md`（接口清单），没有「口径归属」
盘点产物。`sources/` 仍有 26 文件 / 15,199 行，`adapters/` 127 文件 / 23,480 行。
执行顺序已改：**先做口径归属盘点（逐个 source 问：这里算的是原始数据还是口径？），
再按包拆分。**

### 3.4 P1｜阶段 5 做了一半

`schema_audit._table_files` 已改走 `partition_files`（stream-only 分区现在能被审计到，
这是阶段 2 的副产品）。但**日志聚合完全没做** —— 全仓搜不到任何
`log_aggregat` / `aggregate_logs` 实现，判据 12 的 9,516 条只能人肉 grep 分组。

方案原文（§5）：同 `(logger, template)` 每小时聚合，WARN 总量设日阈值报警。

### 3.5 P2｜两条尾巴（都只要 5 分钟）

**`ref_price` 第三处没测试**：`scripts/ops/backfill_ext_ref_close.py:38`
`with_ref_close`。应收敛到 `core_rules.ref_price` 并加断言。

**分钟列第 5 份没钉住**：`data_providers/custom/provider.py:49`
`_MINUTE_COLUMN_ORDER` 手抄 9 列（含 `source`，内容是对的），但
`test_contract_*` 里没有一条断言它等于 `core_schema.MINUTE_COLS`。

### 3.6 数据侧｜ext-only 51 只

`kline_etf_daily_ext/date=2026-11-12` 2,258 只 vs `kline_etf_daily` 2,207 只，
51 只只在 ext 里（上版 76 只）。结构性缺口未修，见
`etf-daily-gap-todo-2026-11-10.md` T6.3。

---

## 4. 建议的执行顺序

1. **重算 ETF enriched**（§3.1）。在主机上跑，别在沙箱跑。跑完抽 2 只 ETF
   核对前复权价是否连续（找除权日前后，确认无跳空）。
2. **提交阶段 2**（§5）。36 个改动 + 8 个新文件，先跑
   `python3 scripts/ops/upgrade_surface.py` 确认 OK 再提交。
3. **收两条尾巴**（§3.5），5 分钟。
4. **阶段 3** + `glob("date=*")` 空壳目录，一起做。
5. **阶段 5 日志聚合**（判据 12 唯一代码侧路径）。
6. **阶段 4** 独立于 TSP，最后做。

---

## 5. 工作区状态（接手必读）

**HEAD `9c979807`，36 个未提交改动。** 阶段 2 的全部成果都在工作区里，**没有提交**。

新增文件（8）：

```
backend/app/services/table_reader.py
backend/tests/conftest.py                              # 偏好文件护栏，防测试污染
backend/tests/test_table_reader.py                     # 25 条
backend/tests/test_no_part_parquet_literals.py         # AST CI 禁令，8 条
backend/tests/test_partition_files_migration.py
backend/tests/test_depth_service_partition_reads.py
backend/tests/test_remove_etf_from_daily.py
backend/tests/test_sector_rotation_prev_close_migration.py
docs/status-2026-11-13-vs-plan.md
```

修改文件（27）：18 个 `app/` 下的读点迁移 + 5 个测试 + 4 个文档
（`handoff` / `review` / `changelog` §55 / `upgrade-manifest`）。

**提交前必做**：

```bash
cd /Users/admin/projects/tsp
python3 scripts/ops/upgrade_surface.py          # 必须 OK
cd backend && .venv/bin/python -m pytest \
  tests/test_table_reader.py tests/test_no_part_parquet_literals.py \
  tests/test_partition_files_migration.py -q     # 应为 62 passed
```

---

## 6. 环境坑（沙箱）

- 沙箱是 **Linux 虚拟机**，`~/projects` 是挂载（`/sessions/<id>/mnt/projects`），
  **改的是真实文件**。但 `backend/.venv` 是 macOS 的 Mach-O，加载失败。
- 预建环境 `/tmp/pyenv`（3.12）。装依赖用
  `uv pip install --python /tmp/pyenv/bin/python <pkg>`（**没有 pip**）。
- **polars 必须锁 `==1.44.1`**（仓库约束 `>=1.44,<1.45`）。装成 2.x 会因
  `collect(streaming=True)` 被移除而让 6 个用例假失败。
- 沙箱**没有主机网络**，`127.0.0.1:8666` 连不上，`launchctl` 不存在。
  需要主机操作的（重启服务、跑 launchd 脚本、重算 enriched）都得在 Mac 上做。
- 单次 bash 调用 ~178 秒硬上限。全量测试要分片。
- `Grep`/`Glob` 工具比 `grep -r`/`find` 快一个数量级（后者常 45–60s 超时）。

---

## 7. 硬约束（不可违反）

1. **不动上游功能**（用户 2026-11-11 明确表态）。判断顺序：能否在本地独占模块
   （`custom/`、`plugins/`、新 `services/*.py`、`scripts/ops/`）等价实现？
   能 → 不改官方文件；不能 → 才改，且**必须登记** `docs/upgrade-manifest.yaml`
   的 `core_patches`（path / level / purpose / patch_points / tests / upgrade_action）。
   绝不按「整个文件选一边」解决冲突。
2. **升级前先跑** `python3 scripts/ops/upgrade_surface.py`，**FAIL 不开始升级**。
3. 测试**绝不能**写真 `data/user_data/preferences.json`。`tests/conftest.py`
   有逐用例指纹护栏（逃生阀 `ALLOW_REAL_PREFS_WRITE=1`）。
4. `data/` 必须保持 `date=YYYY-MM-DD/` 分区，**不引入 `year=`**。
5. 测试卫生问题**不要**登记进 `docs/known-gaps.yaml`（那个文件喂
   `data_integrity` / `daily_health`，混进去会污染数据健康检查）。
6. Web 内容只能走 WebFetch/WebSearch，**禁止** bash/python/curl 抓取。

---

## 8. 关键陷阱清单

- **stream 命名**：上游首次写分区是 `part-stream-{i}.parquet`，第二次追加才合并成
  `part.parquet`。绝大多数交易日只同步一次，所以**永久停留在 stream 命名**。
  所有读必须 glob `part*.parquet`（`partition_parquets()`）。
- **排序陷阱**：`sorted()` 里 `part-stream-0.parquet` 排在 `part.parquet` **之前**
  （`-` 0x2D < `.` 0x2E）。要「优先正式文件」必须显式
  `next((f for f in files if f.name == "part.parquet"), files[0])`。
- **`read_table` 支持未登记表**（如 `depth5`），内部必须用 `TABLES.get()` 而不是
  `get_schema()`，后者对未登记表抛 `KeyError`。
- **ext 表跨分区读必须 `union_by_name=true`**（三代 schema）。
- **ETF 复权因子三个来源**：扶摇 dump（2026-07 起 / 194 只）、
  `etf_adj_factor_derive`（ext 反推，2024 前 `pre_close` 全空）、
  `etf_adj_factor_from_events`（事件换算，能到 2005）。
  `SOURCE_RANK` 决定信任序，`adj_factor_store` 是唯一写入口。
- **LOF 分流**：`16xxxx` 段的 `s` 是单位换算不是份额折算，只走 `u` 不走 `s`。

---

## 9. 文档地图

**活文档**（`docs/` 根）：

- `review-2026-11-12-plan-vs-delivery.md` —— 审核入口，方案 × 成果逐条对照
- `status-2026-11-13-vs-plan.md` —— 2026-11-13 实测对照（本文的前身）
- `data-structure.md` / `data-dictionary.md` —— 表结构与列契约
- `upgrade-manifest.yaml` + `upgrade-playbook.md` —— 升级冲突面
- `known-gaps.yaml` —— 已知缺口（`kind` 必填、必须有 `until` 或 `review_by`）
- `secondary-development-changelog.md` —— 二开台账，**§55 是阶段 2**
- `handoff-2026-11-12-architecture.md` —— 上一份交接
- `etf-daily-gap-todo-2026-11-10.md` / `etf-gap-execution-plan-2026-11-10.md`

**报告在仓库外**：`/Users/admin/projects/audit-2026-11-11-tsp-axdata.md`
（§5 路线图、§6 十二判据、§7「明确不建议做的事」7 条）。

**已归档**（`docs/archive/`，23 份，只作证据）。
`data-remediation-plan-2026-11-05.md` 的 `R3`/`§8.1`/`§8.2` 和
`data-architecture-todo-2026-11-07.md` 的 `D16` 仍被源码注释按章节号引用，
**是归档不是删除，别清理**。

---

## 10. 明确不建议做的事（报告 §7）

1. **不要重写 `daily_pipeline.py`**（1,831 行，耦合重，但它在跑）。
2. **不要为了统一而统一 `plugins/*` 接口**（四个源特性差异是真实的）。
3. **不要引入 ORM / 迁移框架 / 消息队列**（本地优先、单机、Parquet 直读是最大优势）。
4. **不要在阶段 0 动 `MINUTE_OUT_COLS`**（牵动面太大）。
5. **不要为了修 P0-2 改 `kline_sync.py` 写路径**（已用读侧等价修复）。

---

## 附：关于判据 6 的「≥40」

**这条指标本身有问题，不建议当成硬线。**

它的来历是：`partition_parquets` 只有 5 个文件在用，而含 `part.parquet` 字面量的
有 52 个文件，所以拍了个「采用面 ≥40」的目标。**但那个 40 是「52 减掉明显不该改的」，
从来没有独立论证过。**

本轮实测：`app/` 下 import `table_reader` 的 19 个文件 ∪ 直接调
`partition_parquets` 的 14 个文件 = **24 个**。剩下的可迁移面就是
`glob("date=*")` 那 12 个文件（§3.2），迁完约 **36 个**，仍然到不了 40 ——
除非把单文件表（`financials/`、`fund_nav/`、`user_trades/`）也硬改成走
`table_reader`，那是**为了凑数字而加抽象**，正好是报告 §7 警告的事。

**建议**：把判据 6 改成「所有 `date=` 分区拼接读点都走 `partition_parquets` 或
`partition_files`，且 CI 能拦住新违规」—— 这个已经做到了（基线 0/0，AST 判据）。
采用面作为**观测指标**保留，不设硬线。
