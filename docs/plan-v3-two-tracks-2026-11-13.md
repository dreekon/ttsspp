# TSP 优化方案 v3：两条线（2026-11-13）

> 这份文档从**最早的审核方案**开始，把三件事串起来：
> ① 原始方案是什么；② 这几天实际做了什么、又新发现了什么；③ 剩下的怎么分成两条独立的线。
>
> 上游依据：`../audit-2026-11-11-tsp-axdata.md`（与 `tsp/` 同级，仓库外）
> 仓库：`/Users/admin/projects/tsp`　HEAD `9c979807`　工作区 **36 个未提交改动**

---

# 第一部分：原始方案（起点）

## 1.1 审核结论：三个根因

2026-11-11 的只读审核，结论不是「有一堆 bug」，而是**缺一套可执行的契约机制**：

| 根因 | 表现 | 证据 |
|---|---|---|
| **契约靠复制传播** | 列清单 / 公式 / 路径 3–5 处手工复制 | 分钟列 5 份、`ref_price` 4 份、`adj_factor_etf` 3 写者 |
| **边界只写在文档里** | Protocol / plugin.yaml / docstring 无测试断言 | `part.parquet` 陷阱 docstring 写得很清楚，但 52 个文件各自手写路径 |
| **状态由自己申报** | 就绪判定读自写 JSON，不读分区 | `compute_readiness` 读 `result["universe_size"]` |

## 1.2 原始路线图（六阶段）

| 阶段 | 内容 | 排序理由 |
|---|---|---|
| **0 止血**（1–2 天） | 8 项：解除辅助任务阻断主任务、失败熔断、状态登记下沉、`_derive_bps`、分区首写漏读、因子三写者、`enriched_rows_for`、known-gaps 上界 | 系统还在跑，先让它出错时不连环炸 |
| **1 契约变成代码**（1–2 周） | 新建 `core_rules/`，4 份分钟清单、4 份 `ref_price` 收敛到 1 份 | 没有权威契约，后面的收敛没有判据 |
| **2 读路径收敛**（2–3 周） | `read_table()` + CI 禁令，44 个 service 迁移 | 消除 P0-2 复发条件 |
| **3 状态由数据推导**（1–2 周） | `compute_readiness` 改读分区扫描结果 | 要「数磁盘」，得先有可靠的数磁盘入口 |
| **4 axdata 边界归位**（3–4 周） | `sources/` + `adapters/` 按源拆 9 个包 | 独立仓库，风险面独立，放最后 |
| **5 持续项** | `schema_audit` stream-only 检查 + 日志聚合 | 不排期 |

## 1.3 原始验收判据（12 条）

连续失败轮次 ≤3、晚入库 0 天、状态触发路径 4/4、known-gaps 无界 0 条、
`part.parquet` 字面量 ≤5、`partition_parquets` 采用面 ≥40、分钟列契约 1 份、
`ref_price` 实现 1 份、插件导入 `core_rules` 4 个、管道 ≤15 分钟、
状态与分区一致、日 WARN ≤3,000。

## 1.4 原始方案的「七条禁令」

不要重写 `daily_pipeline.py`、不要统一 `plugins/*` 接口、不要引入 ORM/迁移框架/消息队列、
不要在阶段 0 动 `MINUTE_OUT_COLS`、不要为修 P0-2 改 `kline_sync` 写路径，等等。

**这份方案的价值在于排序**：先止血（正在错数据）→ 再建机制（防止再错）→ 再收敛结构。
**它的盲区在于范围**：整个方案只覆盖了**数据链路**，没有一条涉及「功能边界」。

---

# 第二部分：这几天的发现与整改

## 2.1 阶段 0 / 1：已交付（8/8 + 契约层）

| 项 | 落点 | 与原方案的偏差 |
|---|---|---|
| 0-1 历史修补后置 | `daily_pipeline.py:442` | 一致 |
| 0-2 连续失败熔断 | `pipeline_state.py:297` | 一致（**真实故障从未触发过**，见 §2.4） |
| 0-2b 状态登记下沉 | `daily_pipeline.py:1019` | 一致，4/4 路径 |
| 0-3 `_derive_bps` 真做除法 | `plugins/axdata/provider.py:1219` | 顺带修掉「只取前 100 只」（覆盖 1.7%） |
| **0-4 分区首写漏读** | `pipeline_state.py:84/128/395` | **改为读侧修**，`kline_sync` 写路径一字未动 |
| 0-5 因子三写者 | 新增 `adj_factor_store.py`（唯一写入口 + `SOURCE_RANK`） | 一致 |
| **0-6 `enriched_rows_for`** | `pipeline_state.py:73` | **读失败返回 0 而非抛错**（调用方要布尔值） |
| 0-7 known-gaps 上界 | `known_gaps.py:72` | 一致，10/11 有界 |

阶段 1：新增 `app/core_rules/{schema,units,ref_price,price_limits}.py`（791 行，零 `app.*` 依赖），
4 份分钟列副本改指权威，4 条 `test_contract_*_cols` 逐字相等。

**0-4 的改法是整个方案最重要的一个信号**：原方案要求改写入端（`kline_sync.py:505-522`），
最后改成读侧 glob `part*.parquet`。理由是用户 2026-11-11 定的第一原则——
「不动上游功能，方便后续升级」。这个原则从此决定了后面所有技术选择。

## 2.2 阶段 2：已交付，但**口径被修正过**

### 原判据是错的

原方案要求：`part.parquet` 字面量 **150 行 / 52 文件 → 0**。

实测后发现 `part.parquet` 有三种用途，只有第一种是 bug：

| 桶 | 判定 | 举例 |
|---|---|---|
| `date=` 分区拼接读 | ❌ 真 bug | `date=2026-11-12/part.parquet` 拼路径 |
| 单文件表落盘名 | ✅ 契约本身 | `financials/`、`ext_data/<id>/`、`fund_nav/`、`user_trades/` |
| 写路径 | ✅ 落盘契约 | `depth_service._persist`、`kline_sync._write_minute_partition` |

**照原判据做，会把正确代码改坏。** 按真实口径重测，可迁移读点只有 **9 行 / 6 文件**。

### 交付内容

1. **`backend/app/services/table_reader.py`**（新，540 行，本地独占模块，不碰上游）。两层导出：
   - 要数据：`read_table(table, start, end, *, phase, columns, data_dir)`
   - 要结构：`partition_files` / `has_data` / `partition_day_names` /
     `latest_available_day` / `recent_available_days`
2. **CI 禁令改为 AST 判据**（`tests/test_no_part_parquet_literals.py`，282 行）。
   判据是「同一表达式里既有 `date=` 又有 `part.parquet`」，变量展开 3 层；
   写路径用 `(文件, 函数名)` 白名单 + 反向测试（函数改名即失败）。**基线 0/0**。
3. **9 处读点迁移**：`depth_service` ×3、`regime_builder` ×2、`schema_audit`、
   `mining_schedule`、`remove_etf_from_daily`、`strategy/market_data`。
4. **顺带修 `table_reader` 自身缺陷**：docstring 承诺支持未登记表（`depth5`），
   但内部走 `get_schema()` 会抛 `KeyError`。改成 `TABLES.get()` + footer 探测。

### 验证

定向回归 **1228 passed / 2 skipped**。真实数据对拍逐项相等：
`enriched_date_set` 6508==6508、`_table_files` 6508==6508、
`mining_schedule` digest `9fba41c4a6a1` 逐字节相同、ext 4366==4366。
`upgrade_surface.py` **OK**（77 官方改动 / 315 本地新增 / 77 已登记 / 74 新增模块）。

### 规模（回答「是不是大调整」）

`backend/app` 共 **137,238 行**。阶段 2 改了 18 个文件，**+385 / −169，合计 554 行，占 0.40%**。
单文件最大改动 `index_sync.py` `+43/−28`。新增的 `table_reader.py` 完全不碰上游。

18 个文件里：**12 个官方文件**（已登记 `core_patches`）、5 个本地新增模块、
1 个基线里不存在的本地新文件（`remove_etf_from_daily.py`，`git cat-file` 确认）。

**结论：不是大调整，是读侧的小改动，写路径一个字没动。**

## 2.3 阶段 2 之后新做的事：ETF 因子落库

**背景**：`adj_factor_etf` 停在 303 行 / 223 只（2026-07-01 起），计划中的 2,509 行一直没落地。
原判断是「必须重启 AxData 服务，沙箱连不上 `127.0.0.1:8666`，只能用户手动做」。

**这次发现原判断不完整**：事件表**就在盘上**
（`axdata/data/core/fund_etf_dividend.parquet`，2,715 行 / 468 只 / 2005-08-15 起）。
服务不认这张表是因为进程加载的是旧代码，但**数据本身已经落盘**。

**做法**：写一个只实现 `query_paged` 的本地 client，注入 `derive()`，绕开 HTTP。

**结果**：

| 项 | 值 |
|---|---|
| 写入前 | 303 行 / 223 只 / 2026-07-01 → 2026-11-11 |
| **写入后** | **2,509 行 / 540 只 / 2005-08-15 → 2026-11-11** |
| 净增 | 2,206 行 / 400 只 |
| 已有 303 行 | **一行未改** |
| 数据质量 | 0 空值 / 0 重复键 / 0 条 `ex_factor ≤ 0` |
| 与 provider 对拍 | 267 条命中 **196** 条，相对误差中位 **0.0059%**、p95 0.048%、最大 0.075%，**0 条 >0.1%** |

未命中的 71 条全是 `180xxx` / `508xxx` 公募 REITs（新浪不为它们发布 hfq.js）。

**但有一件事没做完，而且它是整个计划里唯一「数据现在是错的」项**：
`kline_etf_enriched` 仍是旧口径（5,318 分区 / 2004-12-20 → 2026-11-12）。
新增的历史因子不会自动改变已落盘的前复权价，**400 只标的历史前复权价目前是错的**。

## 2.4 这几天新发现的问题（原方案没有的）

### ① 判据本身会定错

| 判据 | 原目标 | 问题 |
|---|---|---|
| 5 | 字面量 150 行 → 0 | **照做会把正确代码改坏**（已修正为「分区拼接归零」） |
| 6 | `partition_parquets` 采用面 ≥40 | **40 是「52 减掉明显不该改的」拍出来的**，无独立论证 |

判据 6 实测：`app/` 下 import `table_reader` 19 文件 ∪ 直接调 `partition_parquets` 14 文件 = **24**。
剩下能迁的只有 `glob("date=*")` 那 12 个文件，迁完约 **36**，到不了 40 ——
除非把单文件表也硬套抽象，那正是原方案 §7 自己警告的事。

**教训**：判据服务于目标；目标错了就改判据，不要为了让判据达标去扭曲代码。

### ② 「配置达标但未实战验证」是个说不清的状态

判据 1 的熔断常量是 3，测试也过了，但**真实故障一次都没触发过**。
11-12 夜间 4 轮 `core_ready=false` 全部发生在熔断提交 `56fe6de7`（07:35:03）**之前**，
所以不能用它们判断熔断是否有效。

这类「写完了但没被现实检验过」的项，需要一个明确的标记，不能和「已验证」混在一起。

### ③ 缺观测层，每个阶段都在手工对拍

阶段 2 我手写了 6 次对拍脚本，每次都是一次性的，用完就扔。下一阶段再改读路径还得重写。
这是原方案最大的隐性成本。

### ④ 沙箱与主机的边界

- 沙箱是 Linux 虚拟机，`~/projects` 是**挂载**（`/sessions/<id>/mnt/projects`），改的是真实文件。
- 但 `backend/.venv` 是 macOS Mach-O，加载不了；`launchctl` 不存在；`127.0.0.1:8666` 连不上。
- 后果：**凡是要写大量分区的操作（enriched 重算），必须在 Mac 上跑**。
  沙箱挂网络盘，`daily_repair_files("etf")` 要 glob + 逐个校验 5,458 个分区
  （单是 `glob("date=*/*.parquet")` 就要 7.6s），单只 ETF 全历史超过 170s 工具超时。

### ⑤ 上游服务不认表 ≠ 数据不存在

见 §2.3。以后遇到 `Unknown AxData table`，先查 `axdata/data/core/<table>.parquet` 是否已落盘，
再决定要不要重启服务。

---

# 第三部分：两条线

## 3.0 为什么要分线

原方案和这几天的整改，**100% 是数据链路**。12 条判据逐条看：11 条是数据正确性 /
契约唯一性 / 状态可信度，1 条是契约传播。**没有一条关于「功能边界」。**

用户从一开始就提过另一件事：**「我们自己做的功能很散」**。这件事从审核到方案到整改，
**完全没人碰过**。

两件事的性质不同，混在一条线上会互相污染：

| | 数据治理线 | 功能治理线 |
|---|---|---|
| 目标 | 数据不错、状态不骗人 | 功能边界清楚、没有死代码 |
| 性质 | 修正确性 | 做减法 |
| 改动方式 | 尽量不动行为 | 会删东西、会合并 |
| 风险 | 改错数据 | 删错功能 |
| 验收 | 对拍 + 故障注入 | 引用图 + 调用计数 |

**分线原则**：数据线按原计划走完；功能线**先只做盘点，不动代码**，盘完再决定删什么。

---

## 3.1 数据治理线（主线，继续按原方案）

### 顺序

| 序 | 任务 | 工作量 | 风险 | 备注 |
|---|---|---|---|---|
| 1 | **ETF enriched 重算** | 主机 1–2 小时 | **中**（写 5,318 分区） | 唯一「数据现在是错的」项 |
| 2 | **提交阶段 2** | 30 分钟 | 低 | 36 改动 + 8 新文件；先跑 `upgrade_surface.py` |
| 3 | 观测层：对拍 harness | 1 天 | 无（只读） | 一次投入，后面每阶段复用 |
| 4 | 观测层：日志聚合 | 1 天 | 无（只读） | 判据 12 从「数总数」升级成「按模板看速率」 |
| 5 | 两条尾巴 | 30 分钟 | 无 | 见下 |
| 6 | **阶段 3：状态由数据推导** | 1–2 周 | 中 | 含 `glob("date=*")` 空壳目录（12 个文件） |
| 7 | ext-only 51 只 | 待评估 | 中 | `kline_etf_daily_ext` 2,258 vs `kline_etf_daily` 2,207 |
| 8 | 阶段 4：口径归属盘点 | 独立 | 低 | **砍掉「按包拆分」**（见下） |

### 关于 1：先量再跑，别直接全量

受影响的行只从**每只标的第一个变动的除权日**往后才不对，不需要所有标的都从 2005 重算。
现有 `first_daily_date(data_dir, changed)` 取的是 400 只里最早的那个日期当统一起点，
等于把 400 只都从最早那天重写。

**建议先做一个只读测量**：400 只里每只的「首个变动日」分布是什么样。
如果大部分集中在 2026 年，实际要重写的分区可能只有几百个而不是 5,318 个。

```python
from app.indicators.pipeline import recompute_daily_symbols
recompute_daily_symbols(repo, "etf", start=date(2005,1,1), symbols=changed)
```

`EnrichedPublication` 带心跳认领 + 原子写，中断不留脏锁
（已确认 `data/.matrix_generation_etf.json` 仍是 `"state":"ready"`）。

### 关于 3/4：观测层为什么提前

原方案把日志聚合放在阶段 5（不排期），但它**是唯一能「看见」的手段**。
判据 12 的 9,516 条里 3,515 条是同一个模板，聚合之后一眼就看见，不用 grep。
阶段 3 要改的就绪判定，也需要先能观测。

**对拍 harness 的最小形态**：

```
给定 data_dir → JSON 快照：每张表 {分区天数, 文件总数, 总行数, 每分区 SHA256}
diff 两份快照，区分「行数变了」和「行数没变但内容变了」
```

只读，不改数据。做完之后阶段 2 那 6 次手工对拍可以重放，以后每次改读路径都是一条命令。

### 关于 5：两条 5 分钟的尾巴

- `data_providers/custom/provider.py:49` `_MINUTE_COLUMN_ORDER` 手抄 9 列，
  但没有一条断言它等于 `core_schema.MINUTE_COLS`。改动它不会被任何测试拦住。
- `scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` 无测试，
  应收敛到 `core_rules.ref_price`。

### 关于 6：阶段 3 的范围

`compute_readiness` 仍读自述值：

- `services/pipeline_state.py:155` `universe = int(result.get("universe_size") or 0)`
- `services/pipeline_state.py:240` `"minute_rows": int(result.get("minute_rows") or 0)`

字段语义要拆开：`enriched_rows`（行数）/ `enriched_days`（有数据的天数）/
`minute_rows`（本轮写入，不是合并后总行数——现状放大约 9 倍）。

**同族问题一并做**：`glob("date=*")` 数天数会把「建了目录但没落文件」的空壳算成一天。
实测 **24 个文件**，其中 **12 个还没接入 `table_reader`**：

| 处数 | 文件 |
|---:|---|
| 15 | `jobs/daily_pipeline.py` |
| 4 | `indicators/pipeline.py` |
| 2 | `intraday_persist.py` / `extend_history.py` / `data_integrity.py` / `backtest/matrix.py` |
| 1 | `mining_preflight.py` / `lgdb_backfill_lof_etf.py` / `kline_sync.py` / `integrity_check.py` / `backtest/factor.py` / `api/kline.py` |

**做法**：不逐个改。先在 `table_reader` 加 `partition_day_names(table, *, nonempty=True)`
（默认只返回有数据的天），再按「是否需要非空语义」分类迁移。

### 关于 8：阶段 4 只保留「口径归属盘点」

原方案要求把 axdata 的 `sources/`（26 文件 / 15,199 行）+ `adapters/`（127 文件 / 23,480 行）
按源拆成 9 个包。**这条建议砍掉**，理由：

1. 它与原方案 §7 第 3 条「不要引入抽象 / 不要为了统一而统一」直接矛盾。
2. 重组 4 万行的收益是「看起来更整齐」，风险是全线回归。
3. 报告自己在 2026-11-11 追加过一段：阶段 4 的真正目的是**保证 axdata 不再承担口径职责**，
   而不是「让文件结构符合文档」。如果某个计算长在 `sources/` 里，
   「把它迁到 9 个包里」并不能解决问题——它仍然在 axdata 里算。**该做的是删掉它。**

保留的只有前半句：**逐个 source 问「这里算的是原始数据还是口径？」**，把该删的删掉。
这一步不依赖 TSP 主线，随时可做。

### 判据怎么用

**不重设计，只修定错的那两条**：

- 判据 5 已修正为「`date=` 分区拼接归零」→ 已达标（0/0）。
- 判据 6 的「≥40」**废除**，降为观测指标。理由见 §2.4①。

其余判据当成**仪表**看，不当成规格去满足。特别地，给「配置达标但未实战验证」
的项（判据 1 的熔断）单独标记，不和已验证的混在一起。

---

## 3.2 功能治理线（新立，先只盘点）

### 问题是什么（有数字）

「功能很散」不是模糊感受，是三类可以数出来的东西。

#### ① 退役残留

`services/` 下有 **16 个 `lgdb_*.py`，共 4,077 行**。LGDB 在文档里已明确「已弃用」
（`etf_adj_factor_daily.sh` 注释、changelog §3743）。

其中 **11 个文件、2,755 行，在 `app/` 里没有任何一处 import**：

```
lgdb_trim_ext_columns      92
lgdb_recalc_preclose      246
lgdb_rebuild_ext_split    200
lgdb_quality_audit        380
lgdb_minute_backfill      296
lgdb_finalize_pct         152
lgdb_daily_ohlcv_backfill 285
lgdb_clean_ext_tables     112
lgdb_backfill_lof_minute  249
lgdb_backfill_lof_etf     533
lgdb_adj_factor_backfill  210
```

**最危险的是其中 6 个有测试**（`lgdb_backfill_lof_etf` 甚至有 12 个测试引用）。
也就是说：**测试全绿，但功能已经死了**。这种代码看起来是活的，比明摆着的死代码更危险。

注意 `lgdb_backfill_lof_etf.write_into` 仍被 3 个运维脚本引用
（`repair_etf_daily_missing.py`、`backfill_etf_daily_from_tdx.py`、A12 的写入口径），
**不能整文件删**，要先摘出 `write_into`。

#### ② 重复实现，且语义不一致

`resolve_data_dir` 有 **13 份**，至少 3 种语义：

| 文件 | 找什么 | 失败行为 |
|---|---|---|
| `etf_adj_factor_derive.py` | `data/kline_etf_daily` | 返回 `Path("data")` |
| `remove_etf_from_daily.py` | `data/kline_daily` | `raise SystemExit` |
| `lgdb_minute_backfill.py` | 走 `app.config.settings` | — |

`bare_to_symbol` 有 **4 份**。而 `symbol_codec.py` 的 docstring 第一行写着
「裸 6 位代码 ↔ TSP symbol 的**唯一入口**」，全仓只有 **5 个文件**用它。

这是典型的「权威建了，但没推广」——和阶段 1 的分钟列、阶段 2 的 `table_reader`
是同一个病，只是对象不同。

#### ③ 边界重叠

- 后端 **44 个 api 文件、412 个路由**；前端 **74 个页面**（17 个一级页 + settings 子页）、436 个 ts/tsx。
- `Data.tsx` 一个页面拉 **13 个** api 模块（`data`、`ext_data`、`indices`、`kline`、`mining`、
  `moneyflow`、`monitor_rules`、`regime`、`s10_premium`、`screener`、`settings`、
  `stock_analysis`、`watchlist`）。
- 说明「数据」这个功能没有自己的边界，它是十几个功能的堆叠面。

#### ④ 二开登记里 61% 是 L3

`secondary-development-changelog.md` 登记了 **23 个外挂能力**（A1–A12、B1–B11）：

| 接入方式 | 数量 | 占比 |
|---|---:|---:|
| L2（扩展注册 / 新路由） | 4 | 17% |
| **L3（直接改核心源码）** | **14** | **61%** |
| scheduler 挂载 | 4 | 17% |
| 一次性工具 | 1 | 4% |

61% 走 L3，这就是「散」的结构性来源：14 个独立的源码补丁，分散在
`services/`、`api/`、`jobs/`、`plugins/` 各处，彼此不知道对方存在。

### 为什么不能按「包」重组

原方案阶段 4 的思路是「按包拆分」。但那解决的是**代码放错位置**，
而上面三类问题的共同点是**有东西该消失**：

- 退役残留 → 该删
- 重复实现 → 该收敛（转发 + 断言）
- 边界重叠 → 该先画出边界再谈合并

**拆分只会让死代码换个地方待着。** 删代码是唯一一种「风险随规模下降」的改动——
删得越多，剩下的越清楚。

### 做法：先盘点，只读，出三张表

**这一阶段不改任何代码。** 产物是三份清单，作为后面所有动作的依据。

#### 表 1：死代码清单

对每个 `app/**/*.py` 计算：

| 列 | 含义 |
|---|---|
| 文件 | 路径 + 行数 |
| `app/` 内被 import 次数 | 运行时是否可达 |
| 被 `scripts/` 引用 | 运维脚本是否还在用 |
| 被 `tests/` 引用 | 测试是否还在跑 |
| 判定 | 可删 / 需先摘出函数 / 保留 |

**判据**：`app/` 内 0 引用 **且** `scripts/` 0 引用 → 可删候选。
但**有测试引用的一律标「需人工确认」**，不能自动删（`lgdb_backfill_lof_etf` 就是例子）。

#### 表 2：重复实现清单

对每一类「应该有唯一权威」的东西，列出全部实现：

已知候选：`resolve_data_dir`（13）、`bare_to_symbol`（4）、`ref_price`（3）、
分钟列清单（1 权威 + 5 副本）、`read_table` / `partition_parquets`（2 层）。

| 列 | 含义 |
|---|---|
| 能力 | 例：`resolve_data_dir` |
| 权威在哪 | 现有 `symbol_codec.py` / `core_rules/` / `table_reader.py`，或「尚无」 |
| 全部实现 | 文件:行 |
| 语义是否一致 | 逐个比对，不一致的写出差异 |
| 建议 | 收敛到权威 / 先定权威 / 保留多份（写明理由） |

**判据**：语义不一致的必须先定权威，再转发。`resolve_data_dir` 三种失败行为
（返回默认 / `SystemExit` / 走 settings）不能直接统一，得先确认哪种是对的。

#### 表 3：功能—接口—表映射

对每个一级页面（17 个）和每个 `custom/` 扩展（`assistant`、`paper`、`source_packages`、`wb_tasks`）：

| 列 | 含义 |
|---|---|
| 功能 | 页面名 / 扩展名 |
| 前端文件 | `pages/*.tsx`、`custom/*` |
| 后端 api | 它调了哪些 `api/*.py` |
| 服务层 | 落到哪些 `services/*.py` |
| 数据表 | 读哪些 `data/` 表 |
| 接入方式 | L2 / L3 / scheduler |
| 重叠度 | 与哪些其他功能共用 api / 表 |

**判据**：共用同一张表且共用同一批 api 的，就是「应该合并」的候选。
`Data.tsx` 拉 13 个 api 这种情况会直接暴露出来。

### 盘完之后的动作（先不排期）

按三张表的结果，优先级大致是：

1. **删可删的**（表 1 里「可删」那批）。风险最低，收益最直接。
2. **收敛语义一致的重复**（表 2 里「建议：收敛」那批）。做法同阶段 1/2：定权威 → 转发 → 加断言。
3. **合并高重叠功能**（表 3 里重叠度高的）。这一步才需要产品判断，放最后。

**第 1、2 步可以和数据线并行**，因为对象不重叠（数据线动的是读路径和状态推导，
功能线动的是死代码和路径解析）。第 3 步建议等数据线走完，避免同时改行为。

### 与「不动上游」的关系

功能治理**不能碰官方文件**。所以：

- 删死代码：这 11 个 `lgdb_*.py` 如果都在基线之后新增（`new_modules`），删了不影响升级。
  **需要逐个用 `git cat-file -e <baseline>:<path>` 确认**。
- 收敛重复：权威应放在本地独占模块（`core_rules/`、`symbol_codec.py`、`table_reader.py`）。
  如果某个重复实现位于官方文件里，那只能「官方文件继续用它自己的，本地模块转发到官方」，
  而不是反过来。
- 合并功能：**不做**。合并必然要改官方页面和路由，属于大规模 L3，与第一原则冲突。
  表 3 的产物是**认知**，不是改动清单。

---

## 3.3 两条线的关系

```
数据治理线 ──→ ETF 重算 → 提交 → 观测层 → 阶段 3 → ext-only → 口径盘点
                  │
                  └─ 不碰功能边界

功能治理线 ──→ 盘点（只读，出三张表）
                  │
                  ├─→ 删死代码        ┐
                  ├─→ 收敛重复实现    ┘ 可与数据线并行
                  └─→ 合并高重叠功能  ── 建议数据线走完再做（且只出认知，不动代码）
```

**共享的东西只有一件**：观测层（对拍 harness）。功能线删代码之后，也要用它确认
「删掉的东西确实没人调用」——快照 diff 为 0 就是最好的证据。

---

# 附录 A：硬约束（不可违反）

1. **不动上游功能**。判断顺序：能否在本地独占模块（`custom/`、`plugins/`、新 `services/*.py`、
   `scripts/ops/`）等价实现？能 → 不改官方文件；不能 → 才改，且**必须登记**
   `docs/upgrade-manifest.yaml` 的 `core_patches`（path / level / purpose / patch_points /
   tests / upgrade_action）。绝不按「整个文件选一边」解决冲突。
2. **升级前先跑** `python3 scripts/ops/upgrade_surface.py`，**FAIL 不开始升级**。
3. 测试**绝不能**写真 `data/user_data/preferences.json`。`tests/conftest.py` 有逐用例指纹护栏
   （逃生阀 `ALLOW_REAL_PREFS_WRITE=1`）。
4. `data/` 必须保持 `date=YYYY-MM-DD/` 分区，**不引入 `year=`**。
5. 测试卫生问题**不要**登记进 `docs/known-gaps.yaml`（那个文件喂 `data_integrity` /
   `daily_health`，混进去会污染数据健康检查）。
6. Web 内容只能走 WebFetch/WebSearch，**禁止** bash/python/curl 抓取。

# 附录 B：关键陷阱

- **stream 命名**：上游首次写分区是 `part-stream-{i}.parquet`，第二次追加才合并成
  `part.parquet`。绝大多数交易日只同步一次，所以**永久停留在 stream 命名**。
  所有读必须 glob `part*.parquet`。
- **排序陷阱**：`sorted()` 里 `part-stream-0.parquet` 排在 `part.parquet` **之前**
  （`-` 0x2D < `.` 0x2E）。要「优先正式文件」必须显式
  `next((f for f in files if f.name == "part.parquet"), files[0])`。
- **`read_table` 支持未登记表**（如 `depth5`），内部必须用 `TABLES.get()` 而不是
  `get_schema()`，后者对未登记表抛 `KeyError`。
- **ext 表跨分区读必须 `union_by_name=true`**（三代 schema）。
- **ETF 因子三个来源**：扶摇 dump（2026-07 起 / 194 只）、`etf_adj_factor_derive`
  （ext 反推，2024 前 `pre_close` 全空）、`etf_adj_factor_from_events`（事件换算，到 2005）。
  `SOURCE_RANK` 决定信任序，`adj_factor_store` 是唯一写入口。
- **LOF 分流**：`16xxxx` 段的 `s` 是单位换算不是份额折算，只走 `u` 不走 `s`。
- **沙箱 polars 必须锁 `==1.44.1`**（仓库约束 `>=1.44,<1.45`）。装成 2.x 会因
  `collect(streaming=True)` 被移除而让 6 个用例假失败。

# 附录 C：工作区状态（接手必读）

**HEAD `9c979807`，36 个未提交改动。阶段 2 的全部成果都在工作区里，没有提交。**

新增文件（8）：

```
backend/app/services/table_reader.py                 540 行
backend/tests/conftest.py                            偏好文件护栏，防测试污染
backend/tests/test_table_reader.py                   25 条
backend/tests/test_no_part_parquet_literals.py       AST CI 禁令，8 条
backend/tests/test_partition_files_migration.py
backend/tests/test_depth_service_partition_reads.py
backend/tests/test_remove_etf_from_daily.py
backend/tests/test_sector_rotation_prev_close_migration.py
docs/status-2026-11-13-vs-plan.md
```

修改文件（27）：18 个 `app/` 读点迁移 + 5 个测试 + 4 个文档
（`handoff` / `review` / `changelog` §55 / `upgrade-manifest`）。

**提交前必做**：

```bash
cd /Users/admin/projects/tsp
python3 scripts/ops/upgrade_surface.py          # 必须 OK
cd backend && .venv/bin/python -m pytest \
  tests/test_table_reader.py tests/test_no_part_parquet_literals.py \
  tests/test_partition_files_migration.py -q     # 应为 62 passed
```

# 附录 D：文档地图

**活文档**（`docs/` 根）：

- `review-2026-11-12-plan-vs-delivery.md` —— 审核入口，方案 × 成果逐条对照
- `status-2026-11-13-vs-plan.md` —— 2026-11-13 实测对照
- `plan-and-status-2026-11-13-handoff.md` —— 上一份交接（v2 之前的完整状态）
- `plan-v2-2026-11-13.md` —— v2（判据重设计，本文部分吸收、部分修正）
- `data-structure.md` / `data-dictionary.md` —— 表结构与列契约
- `upgrade-manifest.yaml` + `upgrade-playbook.md` —— 升级冲突面
- `known-gaps.yaml` —— 已知缺口（`kind` 必填、必须有 `until` 或 `review_by`）
- `secondary-development-changelog.md` —— 二开台账，**§55 是阶段 2**
- `secondary-development.md` —— 二开分级（L1/L2/L3）与扩展契约
- `etf-daily-gap-todo-2026-11-10.md` / `etf-gap-execution-plan-2026-11-10.md`

**报告在仓库外**：`/Users/admin/projects/audit-2026-11-11-tsp-axdata.md`
（§5 路线图、§6 十二判据、§7「明确不建议做的事」）。

**已归档**（`docs/archive/`，23 份，只作证据）。`data-remediation-plan-2026-11-05.md`
的 `R3`/`§8.1`/`§8.2` 和 `data-architecture-todo-2026-11-07.md` 的 `D16`
仍被源码注释按章节号引用，**是归档不是删除，别清理**。
