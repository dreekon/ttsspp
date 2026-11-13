# 方案 × 现状对照（2026-11-13 实测）

> 对照基准：审核报告 §5 路线图 + §6 十二个量化判据，原文压缩在
> [`review-2026-11-12-plan-vs-delivery.md`](review-2026-11-12-plan-vs-delivery.md)。
> 本文只做一件事：**把「做完了」和「没做」分开，并给出今天的实测数字**。
> 上一份对照稿的判定是「阶段 0/1 已交付，阶段 2~5 未开始」；一天之后阶段 2 已交付，
> 判据 5/6/2 的状态因此改变。

---

## 0. 一页结论

| 阶段 | 状态 |
|---|---|
| 阶段 0｜止血（8 项） | ✅ 8/8 交付（0-4、0-6 按读侧修复，与方案原写法不同，理由已留档） |
| 阶段 1｜契约变成代码 | ✅ 交付（目标主动收窄为「一个权威 + 被测试钉住的副本」） |
| **阶段 2｜读路径收敛** | ✅ **交付**（2026-11-12 完成，见 changelog §55） |
| 阶段 3｜管道状态由数据推导 | ⬜ **未开始** |
| 阶段 4｜axdata 口径归属盘点 | ⬜ **未开始** |
| 阶段 5｜`schema_audit` + 日志聚合 | 🟡 **部分**（stream-only 已修，日志聚合未做） |

十二个量化判据：**7 达标 / 3 部分达标 / 2 未达标**（上一版是 6/2/4）。

新达标的是 2（ETF 日K 分区已补）、5（分区拼接读点清零）。
6（采用面 6 → 23）仍未到 40，但改善了 3.8 倍。
仍未达标的是 6、12（WARN 9,516）；部分达标的是 1（未实战验证）、7（第 5 份未钉）、
8（`ref_price` 3 份）。

---

## 1. 判据逐项实测

| # | 指标 | 目标 | 2026-11-12 | **2026-11-13 实测** | 判定 |
|---|---|---|---|---|---|
| 1 | 连续失败轮次上限 | ≤3 | 常量 =3 | 常量 `RETRY_MAX_CONSECUTIVE_FAILURES = 3` 未变；仍**未在真实故障中触发过** | ⚠️ 配置达标，未实战验证 |
| 2 | 单日数据晚入库天数 | 0 | ETF 日K 缺 11-12 | **`kline_etf_daily/date=2026-11-12` 已落盘**（00:08，50,693 字节）；`preferences.json` 107 字节、`pipeline_pull_etf=true` | ✅ **已闭环** |
| 3 | 写 `pipeline_state` 的触发路径 | 4/4 | 4/4 | 唯一调用点 `daily_pipeline.py:1290` 未变 | ✅ |
| 4 | 无 `until` 的 known-gaps | 0/11 | 10/11 有界 | 11 条里 **0 条**「无 `until`/`review_by` 且未 closed」 | ✅ |
| 5 | 含 `part.parquet` 字面量的站点 | ≤5 | 150 行 / 52 文件 | **可迁移的「`date=` 分区拼接」= 0 行 / 0 文件**（CI 基线锁 0/0）<br>全部带引号字面量 77 行 / 39 文件 —— 但其中绝大多数是**单文件表和写路径**，本来就不该改 | ✅ **按真实口径达标**<br>⚠️ 按原始字面统计未达标（口径已修正，见 §3） |
| 6 | `partition_parquets` 采用文件数 | ≥40 | 6 | **23**（含 `read_table` / `partition_files` / `has_data` 全部入口） | ❌ 改善 3.8 倍，**仍未到 40** |
| 7 | 分钟列契约版本数 | 1 | 1 权威 + 5 副本（4 钉住） | 未变：`data_providers/custom/provider.py:49` `_MINUTE_COLUMN_ORDER` 仍**无测试钉住** | ⚠️ 同前 |
| 8 | `ref_price` 实现数 | 1 | 3 处 | 未变：`core_rules` / `app/price_limits.py` / `scripts/ops/backfill_ext_ref_close.py:38`；第三处仍**无测试** | ⚠️ 同前 |
| 9 | 插件导入 `core_rules` 的模块数 | 4 | 4 | **4**（axdata/mapping、fuyao/provider、tdxquant/provider、stocksdk/provider） | ✅ |
| 10 | 管道单次耗时 | ≤15 分钟 | 8 分钟 | 未重测（无新管道运行）；阶段 2 改动不在管道热路径上 | ✅ 保持 |
| 11 | `pipeline_state` 与分区一致性 | 一致 | 一致 | ETF 分区补齐后仍一致 | ✅ |
| 12 | 日 WARNING 总量 | ≤3,000 | 8,361 | **9,516 条**（11-12 全天，`backend.log`）；11-13 至今 1,460 | ❌ 未改善（比上版记录的 8,361 多 1,155，口径可能含上一版剔除的部分） |

### 判据 12 的构成（11-12 实测，按 logger 分组）

| logger | 条数 | 说明 |
|---|---:|---|
| `app.plugins.axdata.provider` | 4,604 | 其中 **3,515 条是 `tencent_realtime_snapshot` 10s 超时** |
| `app.services.strategy_cache` | 1,875 | 测试写入触发的缓存失效，非生产噪声（比上版 1,165 涨了 710） |
| `app.services.kline_sync` | 392 | |
| `app.services.preferences` | 382 | 264 条 `minute_data_provider='axdata' 不在可用列表 ['tickflow']` |
| `app.services.minute_refresh` | 332 | |
| `app.strategy.custom_signals` | 296 | |
| `app.tickflow.repository` | 279 | |
| 其余 | ~1,356 | |

前两项各对应一次**运维动作**（调快照超时/批量、把 `minute_data_provider` 改回
`tickflow`），能砍掉约 5,400 条。**不属于代码范围**，本轮仍未动。

---

## 2. 阶段 2 做完了什么（唯一有实质推进的阶段）

方案要求：`repository.read_table()` + CI 禁令，94 处字面量 / 43 文件收敛。

实际交付：

1. **`services/table_reader.py`**（本地独占模块，不碰上游）。导出两层：
   `read_table` 要数据；`partition_files` / `has_data` / `partition_day_names` /
   `latest_available_day` / `recent_available_days` 要「分区 + 文件」结构。
2. **CI 禁令改成按桶计数**。判据从「正则扫行」改成 AST：只有「同一表达式里既有
   `date=` 又有 `part.parquet`」才算违规。写路径用 `(文件, 函数名)` 白名单，
   并有反向测试防止函数改名后静默失效。基线 **0 行 / 0 文件**。
3. **19 个文件接入**，9 处可迁移读点全部改完（`depth_service` ×3、`regime_builder` ×2、
   `schema_audit`、`mining_schedule`、`remove_etf_from_daily`、`market_data`）。
4. **顺带修 `table_reader` 自身缺陷**：docstring 承诺支持未登记表（如 `depth5`），
   但内部走 `get_schema()` 会抛 `KeyError`。改成 `TABLES.get()` + footer 探测。

验证：定向回归 1228 passed；真实数据对拍逐项相等（6508 天集合全等、6508 文件列表
全等、`mining_schedule` digest 逐字节相同）；`upgrade_surface.py` OK（77/315/77）。

**为什么口径改了**：原目标「150 行 / 52 文件降到 0」会把单文件表（`financials/`、
`ext_data/<id>/`、`fund_nav/`、`user_trades/`）和写路径也算成违规 —— 那些地方的
落盘名**就该**叫 `part.parquet`。按真实口径重测，可迁移读点只有 9 行 / 6 文件。
这是本轮唯一一处对方案目标的**实质性修正**，不是降标准。

---

## 3. 没做的，按优先级

### P0｜数据正确性相关，但都不在代码里

**ETF 复权因子历史仍未落地。** `data/adj_factor_etf/all.parquet` 今天实测
**303 行 / 223 只**，日期 `2026-07-01 → 2026-11-11`，与 11-12 的记录完全一致 ——
计划中的 2,509 行 / 540 只**一行都没进去**。原因是 AxData 服务未重启，
`fund_etf_dividend` 表对它不可见，`etf_adj_factor_daily.sh` 无法跑通。
`data/etfadj-launchd.log` 仍是 10-31 的空文件，说明脚本从未成功执行过。
**这一项只能你在主机上做**：重启 AxData 服务 → `bash scripts/ops/etf_adj_factor_daily.sh`。

**ext-only 51 只（上版是 76 只）。** `kline_etf_daily_ext/date=2026-11-12` 有 2,258 只，
`kline_etf_daily/date=2026-11-12` 有 2,207 只，差 51 只只在 ext 里。数量比上版少了，
但**结构性缺口没修**（`etf-daily-gap-todo-2026-11-10.md` T6.3）。

### P1｜阶段 3、4、5 全部未开工

**阶段 3（管道状态由数据推导）** 零进展。`compute_readiness` 仍读自述值：
`pipeline_state.py:155` `universe = int(result.get("universe_size") or 0)`、
`:240` `"minute_rows": int(result.get("minute_rows") or 0)`。这两处是方案点名的
「P1-3 放大约 9 倍」问题，一行没改。

顺带发现一类**同族但独立**的问题，建议并进阶段 3：`glob("date=*")` 数天数会把
「建了目录但没落文件」的空壳算成一天。实测 **45 处 / 22 个文件**，头部是
`jobs/daily_pipeline.py`（**15 处**）、`services/kline_sync.py`、`services/data_integrity.py`。
它不会读到错数据，只会让「已同步天数」偏大 —— 和阶段 2 是同一个病根（不验证分区里
有没有文件），只是表现不同。

**阶段 4（axdata 口径归属盘点）** 零进展。`axdata/docs/` 下只有
`data-interface-inventory.md`（接口清单），没有「口径归属」的盘点产物。
本轮只动了 `fund_etf_dividend` 一条链路。

**阶段 5（`schema_audit` stream-only 检查 + 日志聚合）** 做了一半：
`schema_audit._table_files` 已改走 `partition_files`（stream-only 分区现在能被审计到，
这是阶段 2 的副产品）；但**日志聚合完全没做** —— 全仓搜不到任何
`log_aggregat` / `aggregate_logs` 实现，判据 12 的 9,516 条 WARN 只能靠人肉 grep 分组。

### P2｜两处「方案要求 1 份、实际 3 份/2 份」的尾巴

**`ref_price` 仍有 3 处可执行实现**，第三处 `scripts/ops/backfill_ext_ref_close.py:38`
`with_ref_close` **至今没有任何测试**。这是上版就点名的「本轮唯一一处要求 1、实际 3、
且第 3 处没测试」的地方，**依然没修**。

**分钟列清单第 5 份仍未钉住**：`data_providers/custom/provider.py:49`
`_MINUTE_COLUMN_ORDER` 手抄了 9 列（含 `source`，内容是对的），但
`backend/tests/test_contract_*` 里没有一条断言它等于 `core_schema.MINUTE_COLS`。
改动它不会被任何测试拦住。这一项是 5 分钟就能补的。

---

## 4. 需要你决定的三件事

1. **ETF 因子那 2,509 行要不要现在落**？要落必须重启 AxData 服务（沙箱连不上
   `127.0.0.1:8666`，我做不了）。不落的话，`adj_factor_etf` 会继续停在 2026-07 之后。
2. **判据 6 的 40 是硬指标吗**？现在是 23。剩下能迁的读点里，一部分是 `glob("date=*")`
   数天数那一类（45 处 / 22 文件），迁完能过 40；另一部分是单文件表，迁了没有意义。
   如果 40 是硬线，我建议把「阶段 3 的空壳目录问题」和它合并做，一次解决两个。
3. **判据 12 的 9,516 条要不要动**？其中 5,400 条是两个运维开关（快照超时、
   `minute_data_provider`），改配置就能降，但会影响线上拉取行为，我不建议我单方面改。
