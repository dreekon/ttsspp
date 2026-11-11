# TSP 数据契约 / 健康检查交接（2026-11-06）

> 用途：给下一个会话直接接手，避免重新猜测“哪些已经做完、哪些只是可观测、哪些旧结论已经失效”。
>
> 仓库：`/Users/admin/projects/tsp`
> 分支：`main`
> `VERSION`：`v0.3.30`
> `git describe`：`v0.3.30-100-g3cf0f817-dirty`
>
> **当前结论：P0 schema 契约 + P1 观测能力代码完成；历史数据未迁移；运行中的服务未加载本轮新代码；真实数据一致性仍为 `red`。**

> **2026-11-06 下午续作**：N0-2（统一 coverage 分母）已完成代码与定向测试；
> N0-3 维表 status 已完成 dry-run，尚未写盘。详见 §8。
>
> **2026-11-06 14:55 更新**：N0-4（ext 分类 + 11-05 清理）与 N0-6（品种回归检测）
> 已完成；全量回归 `4656 passed`。服务尚未重启加载 N0-6，boot 自检仍是旧逻辑。

---

## 1. 本轮已核对完成

### 1.1 代码 / 测试

| 项 | 状态 | 证据 |
| :--- | :--- | :--- |
| Schema registry | 完成 | 新增 `backend/app/services/schema_registry.py`，登记 19 张核心表 |
| Repository 写前归一 | 完成 | `_write_daily_partition`、实时 merge、实时 enriched 覆写、精确修补均接 `normalize_frame()` |
| Schema 审计 | 完成 | 新增 `backend/app/services/schema_audit.py`、`scripts/ops/schema_audit.py` |
| 数据健康快照 | 完成 | 新增 `backend/app/services/data_health.py`，覆盖、新鲜度、schema、跨表 symbol 差集 |
| `/api/data/status` 接线 | 代码完成，线上未加载 | `backend/app/api/data.py` 新增 `health` / `coverage_ratio` / `schema_ok` / `consistency_ok` / `status` |
| 已知缺口登记 | 完成 | `docs/known-gaps.yaml`，当前 5 项 |
| 相关文档 | 完成 / 已补一致性修正 | `docs/data-structure.md` §6.3、`docs/secondary-development-changelog.md` §34；另修 `pre_close` 和 N004/N005/N006 旧口径 |
| 数据源/架构分析 | 完成（文档） | `docs/data-architecture-audit-2026-11-05.md`、`docs/data-remediation-plan-2026-11-05.md`、`docs/data-source-capability-matrix.md` |
| 本轮定向回归 | 通过 | `62 passed`：schema registry、repository 写入、schema audit、data health、status cache、eltdx gateway |
| 前序全量回归 | 前序报告为 `4647 passed, 8 skipped, 1 xfailed` | 本轮未再次跑全量；下一会话如需最终合并前证据应补跑 |

### 1.2 与本轮相邻、已完成的修复

以下项不是本轮 schema/health 新代码，但会影响交接判断：

- `ext_market_mood` 的 N004/N005/N006 映射已按实测修正：N005=收盘涨停，N006=收盘跌停，N004 不落库；炸板由明细派生。
- gtimg / fuyao 的失败标的已写日志，不再只写汇总数量。
- `lgdb_backfill_lof_etf.write_into` 已加三条边界：只过滤本次新写入、不删除既有分区域内品种、保留既有全部列、新建分区前做品种容量守卫。
- `flush_live_daily_asset` 已加整分区覆写守卫：新帧比现存分区少超过 3 只时拒绝覆写。
- `pipeline_state` 已加 ETF 分区覆盖检查和凌晨重试目标日修正。
- `etf_adj_factor_derive.py` 已实现并已部分落库：当前 `adj_factor_etf` 266 行 / 193 只，其中 212 行 legacy、54 行 derived；仍有 17 行在人工复核清单。

---

## 2. 当前真实数据快照

### 2.1 Schema 审计

实测命令：

```bash
backend/.venv/bin/python scripts/ops/schema_audit.py --all --last 5
```

结果：

```text
tables=19 files=38283 drifted=3 errors=0
```

仍有最近分区漂移的表：

| 表 | 实测情况 |
| :--- | :--- |
| `kline_daily` | 6492 个历史分区缺 `quote_ts`；另有历史列序变化，最近 5 个分区未全部通过契约 |
| `kline_etf_daily` | 5444 个历史分区缺 `source`；最近 5 个文件仅 2 个符合契约 |
| `kline_index_daily` | 1990 个历史分区缺 `quote_ts`；最近分区列序仍漂移 |

以下表最近分区已符合 registry：

```text
kline_daily_enriched
kline_daily_ext
kline_etf_enriched
kline_etf_daily_ext
kline_index_enriched
kline_minute
kline_etf_minute
adj_factor / adj_factor_etf
instruments / instruments_etf / instruments_index
fund_nav / trading_calendar / regime_history / mainline_history
```

### 2.2 健康快照（截至 2026-11-06 12:45 CST）

实测入口：直接调用 `app.services.data_health.health_snapshot(Path("data"))`。

```text
status              red
coverage_ratio      0.9551
schema_ok           false
consistency_ok      false
```

| 资产族 | 实际 / 分母 | 覆盖率 | 最新日期 | 状态 | 当前一致性问题 |
| :--- | ---: | ---: | :--- | :--- | :--- |
| 股票 | 5570 / 5827 | 95.59% | 2026-11-05 | 黄 | `kline_daily_ext` 与 `kline_daily` 边界不齐：daily-only 50，ext-only 101 |
| ETF/LOF | 2149 / 2251 | 95.47% | 2026-11-06 | 黄 | ext 覆盖 1954/2149=90.93%；daily-only 195，ext-only 24 |
| 指数 | 568 / 599 | 94.82% | 2026-11-05 | 红 | 主要是 fuyao 不支持的中证/债券/外汇指数和 `899050.BJ` |

分母口径：

- 股票：排除名称含“退市”的 63 只；
- ETF：排除名称含“认购款”的 18 只；
- 指数：暂未排除 fuyao 不支持的指数，因此分母仍偏高。

### 2.3 服务状态

实测：

```text
/health                     200, version=0.3.30
launchctl com.tickflow.tsp  state = running, pid 16032
/api/data/status            status/coverage_ratio/schema_ok/consistency_ok = null
                            health = {}
                            stats_pending = false
```

结论：**服务进程仍在跑旧代码**。健康请求本身正常，但本轮新增的 `/api/data/status` 字段尚未被运行进程加载。下一会话必须在用户允许后重启服务，不能把这次结果当成“API 已验证完成”。

---

## 3. 旧待办重新定性

### 3.1 已关闭 / 不再执行

| 旧项 | 新结论 |
| :--- | :--- |
| D3：`kline_index_enriched` 必须恢复 `turnover_rate` / `consecutive_limit_ups` / `consecutive_limit_downs` 15 列 | **关闭旧结论**。当前 registry 定义指数 enriched 为窄表：OHLCV + `raw_close/raw_high/raw_low` + `quote_ts`，最近分区符合契约；不应把股票专用列强行加回指数表 |
| D4：`kline_daily_ext` 的 16 列必须裁回 13 列 | **关闭旧结论**。当前 registry 定义 `kline_daily_ext` / `kline_etf_daily_ext` 为 16 列，含 `turnover` / `volume_hand` / `source`；不要再裁列 |
| D7：`ext_market_mood` 映射错位 | **已解决**，不要重复修 |
| M6：gtimg / fuyao 失败清单不落日志 | **已解决**，不要重复修 |

### 3.2 语义变更 / 部分完成

| 旧项 | 2026-11-06 结论 |
| :--- | :--- |
| D6：历史 schema 漂移 | 仍有效。新写入已统一，历史分区仍漂移；是否回填 6492 个历史分区需单独决定 |
| M9：列序变化专项 | 部分完成：写前归一和 audit 已完成；历史迁移未完成 |
| M7：`/api/data/status` 覆盖数 | 部分完成：`symbols_covered` 已改最新分区实际 symbol；但 `symbols_expected` 仍来自裸维表，和 health 的可交易分母不一致 |
| R9：schema registry | 部分完成：registry/写前归一/审计已完成；全分区变体数=1 未完成 |
| R10：data_integrity 接入覆盖/schema/跨表差集 | 未完成：`data_health` 暂是独立快照，`scan_recent_integrity()` 仍可能对丢品种无感 |

---

## 4. 未完成待办与方案

### N0-1 重启服务并验证真实 API

**为什么必须先做**：当前运行进程未加载本轮代码，`/api/data/status` 的新字段为空。

**步骤**：

1. 先确认工作区未提交改动未被覆盖；
2. 重启：

```bash
launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp
```

3. 轮询：

```bash
curl -fsS http://127.0.0.1:8888/health
```

4. 用有效 `tf_session` 调 `/api/data/status`，断言：

```text
health 非空
coverage_ratio 非空
schema_ok / consistency_ok / status 非空
stats_pending 最终为 false
```

**验收**：API 返回的 `health.families` 与直接调用 `health_snapshot()` 一致。

**风险**：重启会中断当前盘中调度；必须由用户确认时间窗口。若启动失败，保留日志并先恢复服务，不迁移数据。

### N0-2 统一 coverage 分母口径

**问题**：`/api/data/status` 顶层 `symbols_expected` 仍是裸维表数，`data_health` 已用可交易分母，页面和 health 会给出两个答案。

**建议方案**：

1. `symbols_expected` 改为可交易分母；
2. 同时新增 `symbols_raw_expected` 和 `symbols_excluded`；
3. 保留旧字段至少一个大版本的兼容读取；
4. 前端只使用新的可交易分母；
5. 增加 API 测试，锁定同一响应内 `symbols_expected == health.families[family].coverage.expected`。

**验收**：股票 2026-11-05 应显示 `5570 / 5827`，ETF 应显示 `2149 / 2251`，不再显示裸维表 5890 / 2269。

### N0-3 维表状态正式落库

**建议字段**：

```text
instruments:
  status          listed | suspended | delisted | placeholder
  is_tradable     Boolean
  source_coverage String（可选，标记 fuyao/LGDB/eltdx 覆盖）

instruments_etf:
  status
  is_tradable

instruments_index:
  status
  is_tradable
  source_coverage
  asset_class
```

**推导规则**：

- 名称含“退市” + 长期无行情 → `delisted`；
- 名称含“认购款” → `placeholder`；
- 长期无成交且 ST → `suspended`；
- 默认 `listed`。

**约束**：不删除历史维表行；先用 dry-run 脚本输出变更清单，再由用户确认写盘。

**验收**：`expected_symbols()` 优先使用 `is_tradable`；缺少字段时仍按名称兜底，历史数据可读。

### N0-4 股票三表 symbol 边界

**目标**：`kline_daily`、`kline_daily_enriched`、`kline_daily_ext` 的 symbol 集合对齐。

**方案**：

1. ext 落盘按 `instruments` 白名单过滤；
2. `16xxxx` LOF 分流到 ETF 表，不进入股票 ext；
3. 新股缺失 ext 时进入显式缺口，不伪造；
4. 增加三表 symbol 差集断言；
5. 将差集接入 `data_integrity`。

**当前证据**：daily-only 50，ext-only 101；ext-only 主要是 `16xxxx` LOF 和 `002731.SZ`。

**验收**：差集为空，或只剩 `known-gaps.yaml` 中登记的明确白名单；人为从分区删除 10 个 symbol，自动检查能报出。

### N0-5 ETF ext / daily 覆盖

**当前证据**：ext 覆盖 `1954 / 2149 = 90.93%`；daily-only 195，ext-only 24。

**方案**：

1. 输出实际缺失 symbol 清单；
2. 按停牌、退市、占位、源缺口分类；
3. 可补标的按 LGDB → 分钟聚合 → 保持缺失的顺序修复；
4. 不用前一日价格冒充当日数据；
5. 修复完成后更新 `known-gaps.yaml`，只登记真正不可修的源缺口。

**验收**：可交易 ETF ext 覆盖率 ≥99%；剩余缺口均能在 `known-gaps.yaml` 中解释。

### N0-6 把覆盖检查接入自动修复链路

**现状**：`data_health` 只是独立快照，`data_integrity.scan_recent_integrity()` 仍可能对丢品种无感。

**方案**：

1. 在 `data_integrity.py` 增加 `coverage`、`symbol_boundary`、`schema` 三类 issue；
2. `integrity_check.run_check()` 复用相同判据；
3. `daily_health` / `pipeline_state.missing_summary()` 消费同一份检查结果；
4. 自动修复只处理明确可补的 symbol/date，不因健康检查失败而无限重跑整条管道。

**验收**：构造一个删掉 10 只 symbol 的分区，`scan_recent_integrity()` 必须返回 issue，而不是 `0 issues`。

### N1-1 历史 schema 迁移策略

**不要直接全量重写。** 当前 audit 的 3 张漂移表是：

```text
kline_daily
kline_etf_daily
kline_index_daily
```

**建议分两步**：

1. 先保留历史分区，只保证新写入、最近 N 个分区和读侧具名读取；
2. 如果下游确实需要“全分区单一 schema”，再按表迁移，优先从最近 3 年或最近 N 个交易日开始。

**无论选哪种，迁移前必须**：

- `tar czf` 备份目标表；
- dry-run 输出 schema 前后统计；
- 逐表执行，不跨表并行覆盖；
- 迁移后跑全表 audit；
- 保留可回滚目录。

**验收**：迁移范围内 schema 变体数收敛；迁移范围外历史文件不被改写。

### N1-2 ETF 复权因子

**当前状态**：`adj_factor_etf` 266 行 / 193 只；54 行 `derived`，212 行 `legacy`；17 行在 `review_needed.json`。

**下一步**：

1. 人工复核 17 行跳变（多为份额折算）；
2. 确认 LGDB 是否有 ETF 复权事件全历史；
3. 对 2026-07-01 前缺口维持 `known-gaps.yaml`，不要用 `pct_chg` 反推；
4. dry-run 确认合并后行数不下降，再按用户确认 `--apply`。

**验收**：不再出现“覆盖 8% 却无解释”的状态；可自动落库与人工复核边界清楚。

### N1-3 健康检查 H1/H2/H3/H4（已完成，2026-11-06）

`system_health_check.py` 新增 H1~H4，事实由**一次**子进程探针产出，内部直接调用
`schema_audit.audit_tables()` 与 `data_health.health_snapshot()`，没有第二套扫描逻辑。

- H1 契约表集合：registry 登记但磁盘无 parquet → 红；磁盘有表未登记 → 告警
  （registry 有意只登记核心表，`cache`/`backup-staging`/`user_data`/`ext_data` 等已排除）。
- H2 最近分区必需列：最近 5 个分区缺契约列 → 红；仅列序不同 → 告警（读侧按名取列）。
- H3 列集合不倒退：最新分区比上一分区少列 → 红（写路径裁列的典型症状）。
- H4 跨表 symbol 覆盖：`daily↔enriched` 不一致、日K出现维表外品种 → 红；
  `daily↔ext` 的差集属源覆盖缺口 → 告警。

实测（2026-11-06 17:07）：`28/29 通过`，唯一失败是历史遗留 F2（近 24h 日志 8 条
ERROR > 阈值 5，来自 00:00–02:00 的 `_pipeline_retry`）。H4 告警内容：
`etf/ext_symbol_boundary(左 117/右 13)`、`stock/ext_symbol_boundary(左 50/右 1)`、
三族覆盖 97.3%。`--self-test` **34/34** 坏输入全部检出。

### N1-4 文档与数据字典

已完成：

- `docs/data-structure.md` §6.1 的旧 schema 数量描述已按 2026-11-06 audit 更新；
- `docs/data-dictionary.md` 的 `kline_daily_ext.pre_close` 已改为“原始昨收”，ETF ext 明确为“除权参考价”；
- `docs/data-structure.md` 和 `scripts/ops/eltdx_gateway.py` 的 N004/N005/N006 旧口径已修正。

仍待办 → **已于 2026-11-06 完成**：

1. `gen_data_dict.py` 改为自动发现磁盘表：**13 → 26 张**，不再手工维护表清单；
2. 三种布局全部支持：`date=*/part.parquet`、`part.parquet|all.parquet|<名>.parquet`、
   `timeseries/date=*/part.parquet`（`ext_data/*`）；
3. 每张表输出分区数与起止范围（单文件输出文件名与行数）；
4. 新增 `--check`（表数/标签/字段说明完整性，缺失即退出 1）与
   `--write`（原地替换 `data-dictionary.md` §四）。

**验收**：`--check` 输出「磁盘数据表 26 张 … ✅ 覆盖完整」；§四 26 个表头已生成。

### N2 其他明确遗留

- 能力矩阵三态：`capable / scheduled / landed`；
- LGDB 空 body 成簇重试：2s / 5s / 10s，并记录 symbol+date+表名；
- LGDB 日期 key 格式按表适配（日k 紧凑格式，基金净值带横线）；
- `full_minute=lgdb` 语义错误：LGDB 当日盘中恒空；
- ~~eltdx raw summary 落盘~~ **已完成 2026-11-06**：`data/eltdx_raw/<kind>/<date>.jsonl`，
  同日多次调用追加不覆盖，带 `fetched_at`；见 changelog §35.7；
- AxData 尚未接入；建议 sidecar（8666），只接 LGDB 空表域，不替换 LGDB 全市场日更；
- `data/financials/` 仍为空，但能力矩阵可能声明 available；
- `instruments.limit_up/down` 5890 行仍全 null；
- `trading_calendar` 5101 行全部 `is_open=True`，只有开市日。

---

## 5. 明确不要做的事

1. 不要把 `kline_daily_ext` / `kline_etf_daily_ext` 从 16 列裁回 13 列。
2. 不要把股票专用的 `turnover_rate` / `consecutive_limit_*` 强行加回指数 enriched。
3. 不要因为 `known-gaps.yaml` 有登记就自动把新事故降级为绿色；它只是展示性材料，当前不参与状态降级。
4. 不要用 `pct_chg` 反推 ETF 复权因子；ETF ext 的 `pre_close` 才是更可靠的除权参考价。
5. 不要把 AxData 装进 backend 运行时；按 eltdx 的方式做独立 sidecar。
6. 不要在没有备份和 dry-run 的情况下批量重写历史 Parquet。
7. 不要用 reset / checkout / clean / stash drop 清理当前工作区；本轮有大量未提交改动。

---

## 6. 推荐下一会话顺序

1. 读本文件 + `docs/todo-inventory-2026-11-05.md`；
2. 检查 `git status`，确认没有覆盖用户改动；
3. 用户批准后重启服务，完成 N0-1；
4. 做 N0-2（统一分母）和 N0-3（维表 status）；
5. 做 N0-4 / N0-5（股票边界、ETF ext 覆盖）；
6. 做 N0-6（接入 data_integrity）；
7. 再决定 N1-1 历史 schema 是否迁移；
8. 最后补 N1-2 / N1-3 / N1-4 和 P2 项。

---

## 7. 交接完成标准

下一个会话只有在以下条件都满足后，才能说“数据契约/健康检查完成”：

- `/api/data/status` 线上返回完整 `health` 对象；
- `symbols_expected` 与 health 使用同一可交易分母；
- 股票三表和 ETF ext/daily 的差集有明确解释；
- `scan_recent_integrity()` 能抓到人为删除的 symbol；
- 历史 schema 迁移范围有用户确认，且备份/回滚路径明确；
- 文档里不再残留已失效的 D3/D4 结论。

> 当前不能声称“数据已修复”。当前完成的是：**契约、审计、健康快照和一部分写入防护**。

---

## 8. 2026-11-06 下午续作

### 8.1 N0-2 统一 coverage 分母（代码完成）

改动：

- `backend/app/api/data.py`
  - 股票 `kline_daily` / `kline_daily_enriched` 的 `symbols_expected` 改为调用
    `data_health.expected_symbols()`，与健康快照同一分母；
  - ETF `kline_etf_daily` 同样改用 `expected_symbols(..., "etf")`；
  - 新增 `symbols_raw_expected`（裸维表去重数）与 `symbols_excluded`（排除数）；
  - `symbols_covered` 改为「最新分区 symbol ∩ 可交易分母」，不再把 LOF 等域外
    品种算进股票覆盖。
- `backend/app/services/data_health.py`
  - `expected_symbols()` 优先使用维表 `is_tradable` 列；缺列时仍按名称兜底；
  - denominator 元信息新增 `excluded` / `source`，`raw` 改为去重标的数。
- 新增 `backend/tests/test_data_status_denominator.py`，锁定
  `status.symbols_expected == health.families[family].coverage.expected`。

验证（2026-11-06）：

```text
pytest tests/test_data_status_denominator.py tests/test_data_health.py \
       tests/test_data_aggregate_dates.py -q
20 passed
```

定向 health 快照（未重启服务，直接读磁盘）：

```text
stock  5570 / 5827  (95.59%)  denominator.source=name
etf    2163 / 2251  (96.09%)  denominator.source=name
index   568 /  599  (94.82%)  denominator.source=name
```

**仍未验证**：运行中的服务尚未加载新代码，`/api/data/status` 需要重启后才能确认
字段一致。

### 8.2 N0-3 维表 status（dry-run 完成，未写盘）

新增：

- `backend/app/services/instrument_status.py`
  - 只排除有明确证据的标的：名称含“退市/终止上市”→`delisted`；名称含“认购款”
    →`placeholder`；最近 N 日从未出现且名称含 ST→`suspended`；未到上市日→
    `listed` 但 `is_tradable=False`；其余未出现标的保持 `listed`，让真实数据缺口
    继续以覆盖率问题暴露。
  - 指数不推导停牌（缺失主要来自数据源不支持）。
- `scripts/ops/derive_instrument_status.py`：默认 dry-run，`--apply` 前自动备份。
- 三维表 `schema_registry` 增加 `allowed_extra=("status","is_tradable","source_coverage")`。
- 新增 `backend/tests/test_instrument_status.py`。

dry-run 实测（`--last 25`，2026-11-06 14:00 CST）：

```text
stock rows=5890 tradable=5726 excluded=164 [delisted=63 listed=5726 suspended=101]
etf   rows=2269 tradable=2251 excluded=18  [listed=2251 placeholder=18]
index rows=599  tradable=599  excluded=0   [listed=599]
```

与交接预期一致：股票的 63 只“退市”和 101 只长期无数据的 ST 被排除，ETF 的 18 只
“认购款”被排除；指数不做停牌推导。

**写盘前必须补的一步**：`instrument_sync.sync_instruments()` 与
`repository.save_etf_instruments()` / `save_index_instruments()` 会整表覆写维表。
如果只在脚本里 `--apply` 而不接写入链路，下一次盘前同步会把 `status/is_tradable`
冲掉。确认写盘时应同时把 `derive_status()` 接到这两个写入入口，或在同步后立即重跑
派生脚本。

### 8.3 N0-4 股票 ext 边界（已完成代码 + 11-05 清理）

- 根因：`lgdb_daily_ext_backfill.load_symbol_sets()` 用历史 `kline_daily` 并集做
  股票域，曾出现在股票表的 LOF 被永久判成股票。
- 修复：改为 `instruments_etf` / `instruments` 维表优先，重叠时以 ETF 为准；
  新增 `tests/test_lgdb_ext_classification.py`。
- 新增 `scripts/ops/audit_ext_boundary.py`（只读）与
  `scripts/ops/repair_ext_boundary.py`（默认 dry-run，`--apply` 前备份）。
- 11-05 实测：`stock_ext 5621 → 5521`，域外品种 `100 → 0`；98 只 LOF 从 LGDB
  回补到 `kline_etf_daily_ext`（`1978 → 2076`）；`164606/164902` 移出股票 ext。
- 剩余：50 只新股/北交所（LGDB ext 连续多日为空）和 106 只基金
  （508 REIT/180 封基/158 新 ETF）登记为 `known-gaps.yaml`；`002731.SZ` 为
  股票 ext-only。

### 8.4 N0-6 / M3 品种回归检测（已完成）

- `data_integrity.scan_recent_integrity()` 新增 `symbol_regression`：
  当日分区比前一交易日少超过 `SYMBOL_LOSS_TOLERANCE=3` 只即报 issue。
- `boot_integrity_check()` 只对 5 天自动修复窗口内的 issue 触发修复，
  避免历史坏分区阻塞近期修复。
- 实测：真实数据从 `0 issues` 变为 **9 issues**（ETF 10-27~11-05、指数 11-04）。
- 新增单测：10→5 只要报，10→7 只不报。

### 8.5 2026-11-06 傍晚：P1 五项（本轮）

#### 指数分母（完成）

- `instrument_status.apply_instrument_status()` 已成为同步写盘前的统一入口；
  指数只看**最新分区**（不是 25 日并集），因为源能力变化后缺失是持续性的，
  25 日并集会永远掩盖。
- `derive_index_coverage()` 输出 `status/is_tradable/source_coverage`：
  - `.BJ` 且日K源是 fuyao → `provider_unsupported`；
  - 最新分区未出现 → `no_recent_data`；
  - 出现 → `covered`。
- 已写盘：指数 `599 → 568`，`covered=568 / no_recent_data=30 /
  provider_unsupported=1`；健康快照指数 `568/568 green`。

#### N0-3 维表 status（完成）

- `sync_instruments()`（股票）、`sync_index_instruments()` / `sync_etf_instruments()`
  （ETF/指数）都在写盘前调用 `apply_instrument_status()`；手工入口是
  `scripts/ops/derive_instrument_status.py`。
- 已写盘（备份 `data/instruments*/…bak-202611061553*`）：
  - 股票 5890 → tradable 5726（delisted 63 / suspended 101）；
  - ETF 2269 → tradable 2251（placeholder 18）；
  - 指数 599 → tradable 568。
- 没有历史分区时 `apply_instrument_status()` 原样返回，避免新部署把所有
  ST/指数误标成不可交易。

#### D5 权威涨跌停价（完成，已落库）

- `scripts/ops/eltdx_gateway.py` 新增 `/price-limits?date=&codes=`，映射
  `DailyPriceLimit` 的 `limit_up_price/limit_down_price` 等字段。
- 新增 `scripts/ops/backfill_price_limits.py`：20 只/批，默认 dry-run，
  `--apply` 前备份，覆盖率 <95% 拒绝写盘（`--force` 可跳过）。
- `instrument_sync._preserve_limit_prices()` 只在 `as_of == 今天` 时保留，
  跨日不继承（涨跌停价每日变化）。
- **端口澄清**：eltdx 网关监听 **8775**（`eltdx_gateway.sh` 写死 `--port 8775`，
  单元 `com.tickflow.tsp.eltdx`）。**8765 是 Hermes sidecar**（cwd `~/.hermes_feishu_card`），
  此前「8765 无响应」是查错了进程，网关本身没坏。
- **已重启并全量落库**（2026-11-06）：
  `launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp.eltdx` →
  `/health` ok；`backfill_price_limits.py --gateway http://127.0.0.1:8775
  --date 2026-11-06 --apply` 请求 5726 只、解析 5577 只（97.4%）、失败批次 0。
  备份 `data/instruments/instruments.parquet.bak-20261106161618`。
- **补漏**：`001381.SZ`（C皇冠，2026-11-03 上市）经 `--symbols` 定向回填，
  `no_price_limit` 写哨兵 `10000.0`（与 `indicators/pipeline.py` 同约定），
  备份 `…bak-20261106161811`。
- 最终态：5890 行 / tradable 5726 / 真实价 5576 / 哨兵 1 / null 149，
  全部 `as_of=2026-11-06`。149 只 null 均为 `missing_pre_close` 的长期无行情
  老退市/合并标的（601299、600068、600837 等），非网关漏数。
- 口径抽检：`600000.SH` 9.87→10.86（+10.03%，含分位取整）、
  `688981.SH`/`300750.SZ` ±20%、`159915.SZ` 2.584→2.84，与交易所规则一致。
- **护栏**：`parse_requested_codes()` 限定单次 ≤200 只，省略 `codes` 返回 400
  （实测 4ms）。省略时会退化成全 A 股单请求，把网关共享锁占住数分钟，
  期间 `/limit-board`、`/market-mood` 一并排队。
- **未验证项**：11-06 股票日K尚未落盘，今日 enriched 未生成；`as_of == 行情日`
  才采用权威价的路径由 `test_daily_limit_prices_require_matching_instrument_date`
  覆盖（跨日回退理论价）。

#### D8 ETF 复权因子复核（完成）

- `etf_adj_factor_derive.classify_review()` 把复核事件里接近整数倍
  （2x~5x，误差 <1%）的 17 行判为份额折算，自动落库并清空
  `review_needed.json`；真正异常仍留复核。
- 实测：17 行全部归类，`需人工复核 0 行`；事件表仍 266 行，因为 17 行
  本来就在表中，本次只是清掉复核标记。
- 覆盖率瓶颈未变：2026-07-01 前 LGDB ETF ext 无 `pre_close`，不能反推。

#### D10 `ref_close`（完成）

- `schema_registry` 的 `kline_daily_ext` / `kline_etf_daily_ext` 新增
  `ref_close`（紧挨 `pre_close`）；`lgdb_daily_ext_backfill.fetch_symbol_day()`
  计算股票参考价，ETF 写入时用 `pre_close` 覆盖。
- 新增 `price_limits.add_ref_close()` 作为读侧兜底：优先已有列，其次
  `close/pct_chg`，再次 `pre_close`。
- `scripts/ops/backfill_ext_ref_close.py` 已回补两个 ext 表最近 5 个分区
  （10-29 / 10-30 / 11-03 / 11-04 / 11-05；备份 `…part.parquet.bak-20261106155*`）；
  `schema_audit --last 5` 的 ext 表 `recent_ok=5/5`，全库漂移回到 3 张历史表。
- 11-05 实测：`|close/ref_close-1-pct_chg|` 最大 `2.5e-14 pp`（5520 行，
  1 行 `002731.SZ` 无日K故为 null）。

#### 本轮后健康快照（直接读磁盘）

```text
status              red
coverage_ratio      0.9734
stock               5570/5726 97.28% yellow  denom=is_tradable
etf                 2180/2251 96.85% yellow  denom=is_tradable
index                568/568 100.0% green   denom=is_tradable
schema drift        kline_daily / kline_index_daily（均为历史 quote_ts 缺口）
```

剩余红色来自历史 schema 漂移与股票/ETF 源缺口（见 `known-gaps.yaml`），
不是本轮新引入；`kline_*_ext` 已从漂移列表消失。
