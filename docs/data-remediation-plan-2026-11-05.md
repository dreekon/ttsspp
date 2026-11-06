# TSP 数据整改与优化方案（2026-11-05）

> 本文是**施工图**，不重复证据。证据在
> [`data-architecture-audit-2026-11-05.md`](data-architecture-audit-2026-11-05.md)，
> 台账在 [`todo-inventory-2026-11-05.md`](todo-inventory-2026-11-05.md)（编号 D*/M* 一一对应）。
> 本文的编号 R1~R12 是「可独立交付的改动单元」。

## 0. 一句话策略

**先让错误可见（1~2 天），再补数据（3~5 天），最后才碰历史重算。**
理由：现在 6 个缺陷里有 5 个是"静默"的——先补观测，后面每修一个都能被自动验证，
否则改完只能靠人肉抽查。

### 0.1 执行状态（2026-11-05 21:40）

| 单元 | 状态 | 证据（已实跑） |
| :-: | :--- | :--- |
| R1 | ✅ 已上线 | 网关重启后 `GET /market-mood?date=20261105` → **86 / 0 / 49**；1703 个分区已按新口径重排；迁移后 MAE 0.71 / 1.10 / 1.10；契约测试 23 passed |
| R2 | ✅ 已上线 | `price_limits.exchange_ref_close()` + `polars_exchange_ref_close()`；5 个单元测试；恒等式校验 max 偏差 0.0094 元 |
| R3 | ✅ 已上线 | `intraday_persist._fetch()` 与 `fuyao/provider.get_index_daily()` 落失败 symbol 清单（明日 18:40 首次产出） |
| R4 | ✅ 已上线 | `/api/data/status` → `daily 5570/5890`、`etf 2182/2269`（改前都是维表数 5890 / 2203 历史并集） |
| R5 | ✅ 已上线（c 口径） | 落库 `adj_factor_etf` **266 行 / 193 只**（212 legacy + 54 derived）；对 212 行权威基准命中 **193/212**、相对误差中位 **0.0000%** / 最大 0.0696%；54 个新增事件当天「复权收益 vs 源 pct_chg」最大偏差 **0.005pp**；193 只 enriched 已重算，无因子标的 40488 行「复权价 == 原始价」 |
| R13 | ✅ 已上线 | 回补写入口径收口（不删品种/不裁列/残缺分区拒建）+ 11-04 现场修复：**2109 → 2189 行**、丢的 87 只取回 80（同源分钟重聚合）、`source` 列恢复、**废成交额 74 → 0**；8 条单测 |
| R9 | 🟡 部分完成（2026-11-06） | `schema_registry.py` + 写前归一 + `schema_audit.py` 已完成；历史分区变体收敛未完成 |
| R10 | ⬜ 待执行（2026-11-06 复核） | `data_health.py` 已能算出 coverage/schema/跨表差集，但尚未接入 `data_integrity.scan_recent_integrity()` |
| R6~R8 / R11~R12 | ⬜ 待执行 | 见 §3 B2/B3 |

> 2026-11-06 的最新交接状态、真实数据快照和下一会话顺序见
> [`data-contract-health-handoff-2026-11-06.md`](data-contract-health-handoff-2026-11-06.md)。

> **R5 执行中推翻过一次口径（2026-11-05 21:5x）**：首版用
> `ex_factor = close_{t-1} / (close_t/(1+pct_chg/100))` 落库了 83 行 / 52 只，
> 事后核验发现 **83 行全部落在 0.1%~0.5%**（基准 212 行中位 1.68%），其中
> **29 行 `pre_close` 与真实昨收完全相等 —— 根本不存在除权**，是 2 位小数价格
> 量化噪声。已 `cp` 备份回滚并从 `pre_close` 重推（见 §3 R5 行）。
> 教训：**"复权收益 == pct_chg" 是恒等式，不能当验证依据**（因子按定义由两者反解，
> 必然自洽）；唯一有效的验证是拿**独立权威基准**（provider 的 212 行）对打。

**回滚方式**：`data/backup-staging/ext_market_mood-before-r1-20261105.tar.gz`（1.1 MB，3409 条目）
解包覆盖 `data/ext_data/ext_market_mood/` 即可回到修前状态。

### 0.2 R13 真因（推翻"多源互相覆盖"的直觉）

2026-11-04 丢的 87 只不是"某个源覆盖了另一个源"，而是**白名单域取窄 + 白名单被用来删行**：

| 检查 | 结果 |
| :--- | :--- |
| 丢失品种在 ETF 维表？ | 在（`instruments_etf` 有 508001/180101） |
| 在 `kline_etf_daily` 前一交易日？ | 在（11-03 共 2176 只） |
| 在 `kline_etf_daily_ext`？ | **不在** ← 回补脚本白名单 = `ext ∩ 维表` |
| 在 LGDB 源当日？ | **不在**（`日k:180101:20261104` 返 `[]`） |
| 在当日 ETF 分钟表？ | 在（80/87 可重聚合） |

所以修复顺序是「权威优先、合成兜底、无数据不造假」：LGDB 取回 0 只，
分钟重聚合取回 80 只，剩余 7 只明确报告为源侧缺口。

## 1. 五源探针复核（2026-11-05 20:xx，按 `tsp-verify-data-source` skill 执行）

| 探针 | 实测 | 判据 | 与文档差异 |
| :--- | :--- | :--- | :--- |
| fuyao 快照 | `rows=5580`，`len==total`，前缀全是 300/002/600/603/688/301/000/920/601/001/605/003，**ETF-like=0** | 覆盖股票、不含 ETF | 文档写 5578，是数量增长，结论不变 |
| TickFlow 实时 | `PermissionError 免费服务不支持实时行情数据` | Free 档无实时 | 一致 |
| gtimg 批量 | 请求 300 → `parsed=300`，`fields=88`，`pct=1.66`（百分数） | 200 + 字段数 ≥33 | 一致 |
| LGDB 裸接口 | `cmd=len&t=日k` → **20,012,165** | 返回整数 | 量级从"1 亿"降到 2000 万，结论不变 |
| LGDB 当日键 | `日k:513100:20261105` → **有数据**（收盘后） | — | ⚠️ skill 写"当日键必然不存在"，**收盘同步后存在**，应改为"盘中不存在" |
| 3021 适配层 | `POST /minute` → 200 + `{"data":[...]}`（600519 当日 09:30 有 tick） | 必须 POST | 一致 |

**探针顺带查出的两个口径事实**（写代码前必须知道）：

1. **同一 KV 表内日期格式不统一**：`日k:513100:20261105`（紧凑），
   `基金净值:518880:2026-11-03`（带横线）。skill 只写了前者，照抄会查询基金净值永远返回空。
2. **LGDB `基金净值` 全表只有 60 个键 = 15 只 × 4 个交易日** —— 全市场净值**不在 LGDB**，
   本地 `fund_nav` 只有 15 只也不是 TSP 的遗漏，是 `collect_nav_morning.py:47` 的 S8 硬编码池。

## 2. 本轮新增的 3 个缺陷（审核报告与待办清单里都没有）

### N1 `pre_close` 三方口径不一致 —— 除权日必错（P1，影响所有直接用它的消费方）

同一天同一只股票，三个值互不相等：

| 标的 / 日期 | 本地 `kline_daily_ext.pre_close` | LGDB 源 `pre_close` | 由 `close/(1+pct_chg/100)` 反推 | 实际 `pct_chg` |
| :--- | ---: | ---: | ---: | ---: |
| `002149.SZ` 2026-10-19 | **30.06** | 30.01 | 30.01 | -1.00 |
| `688610.SH` 2026-10-19 | **113.00** | 80.57 | 80.57 | -1.69 |
| `300540.SZ` 2025-06-16 | **22.65** | 16.116 | 16.14 | +0.991 |

**实测规律**：把「`|close/pre_close-1 - pct_chg| > 0.05pp`」的行拉出来，
与 `adj_factor` 当日除权事件做集合比较 —— **10-19 是 16 行 vs 16 个事件、集合完全相等；
10-20 是 17 vs 17、完全相等**。也就是说：**这不是脏数据，是除权日两个字段口径不同**
（`pre_close` 存的是**原始昨收**，`pct_chg` 是**按除权参考价**算的）。

**影响面**：任何用 `ext.pre_close` 算涨跌幅、算涨跌停价、算振幅的代码，
在除权日会错到 28pp。`kline_daily_enriched` 不受影响 ——
它用 `raw_close` 序列 + 复权比例变化自己重建 `_prev_raw_close`（`indicators/pipeline.py:818-833`），
这也是为什么 526 只样本与 eltdx 权威涨跌停价 0 差异。

**改法（R2）**：`kline_daily_ext` 落盘时**同时存** `pre_close`（原始昨收，保语义）
与 `ref_close = close/(1+pct_chg/100)`（除权参考价，交易所口径）；字典里写清两者差别。
不覆盖原列，避免打断现有读方。

### N2 全市场 ETF 净值无源（P1，影响溢价/折价与折溢价策略）

LGDB `基金净值` 只有 15 只；本地 `fund_nav` 也是同样的 15 只（`collect_nav_morning.py:47` 硬编码）。
要做全市场 ETF 溢价率，只能扩 `eastmoney` 采集池（该表 `source` 已经是 eastmoney，链路现成）。

### N3 LGDB 「偶发空 body」是**成簇**发生的，不是低频

`日k:002149` / `688610` 连续 4 次请求全部空 body，紧接着同一批请求 7/7 全部正常。
现有读路径的重试是"单次 sleep 后重试"，遇到这种成簇空 body 会连穿。
**改法**：重试阈值改成"连续 N 次空 → 退避 2s/5s/10s"，并在最终失败时记录 symbol+date+表名。

## 3. 整改单元（可独立交付）

### B1 止血（1~2 人日，先做）

| # | 对应 | 改哪里 | 怎么改 | 验收 | 工时 | 风险 |
| :-: | :--- | :--- | :--- | :--- | :-: | :--- |
| R1 | D7 | `scripts/ops/eltdx_gateway.py:191-193` | `limit_up ← N005`、`limit_down ← N006`、`broken ← 明细 count(limit_type==3)`；`N004` 不落库（语义未证实）；raw summary 原样存 JSON | 11-05 = **86 / 0 / 49**；54 日样本 MAE：涨停 0.69、跌停 1.07、炸板 1.13（见 §8） | 0.5 | 低（后端无消费方） |
| R2 | N1 | `lgdb_daily_ext_backfill.py` + 实时 ext 写入路径 | 加 `ref_close` 列；字典写清 `pre_close`=原始昨收 | 除权日 `|close/ref_close-1-pct_chg|` < 0.01pp | 0.5 | 低（只加列） |
| R3 | M6 | `intraday_persist.py:294-301`、`plugins/fuyao/provider.py:471-528` | 失败 **symbol 列表**落日志（截断 50 个）+ 计数；ETF 分支保留 `etf_failed` | 日志能 grep 到具体代码；连续 3 天可回答"缺哪几只" | 0.5 | 低 |
| R4 | M7 | `backend/app/api/data.py:280-284` | `symbols_covered` 改读当日分区实际 symbol 数；新增 `symbols_expected` | 页面 11-05 显示 `5570 / 5859`，不再是 5890 | 0.5 | 低（需前端兼容新字段） |

**R1 的回补**：1703 个分区，脚本按日调网关 `/market-mood` 重写即可；
建议先只回补最近 250 日（覆盖策略实际会看的窗口），更早的留档不改（价值低、上游 summary 可能也已变）。

### B2 补数据（3~5 人日）

| # | 对应 | 改哪里 | 怎么改 | 验收 | 工时 |
| :-: | :--- | :--- | :--- | :--- | :-: |
| R5 | D8 | 新增 `etf_adj_factor_derive.py` | **反推事件因子** `ex_factor_t = close_{t-1} / pre_close_t`（`pre_close` = 除权参考价，ETF ext 口径），`|f-1|>0.1%` 落事件，补 `source` 列；昨收取完整日K并要求对齐上一交易日；单日 >50 只判系统性偏移 | 对 212 行权威基准命中 193/212、相对误差中位 0.0000% / 最大 0.0696%；落库 266 行 / 193 只 | 1.5 |
| R6 | D1 | `intraday_persist.py` + `daily_pipeline` | ETF 收盘后校验「维表 − 当日落盘」差集，非白名单则重试一次 + 写 `data_integrity` | 连续 5 日缺品 ≤5 只 | 1.0 |
| R7 | D9 | ext 落盘处 | 按 `instruments` 白名单过滤；LOF 分流到 ETF 表；加「三表 symbol 相等」断言 | 三表差集为空 | 0.5 |
| R8 | D2 | `provider.py` + `instruments_index` | 失败清单日志；维表加 `source_coverage` 标记，分母排除 fuyao 不覆盖的（25 只中证系列 + 6 只债券/外汇 + 899050.BJ 单定源） | `落盘/可得分母 ≥ 99%` | 1.0 |

**R5 为什么可行（已实测）**：`159221` 2026-10-21 除息，源给 `pre_close=1.141`、`close=1.125`、
`pct=-1.4`；前一交易日原始收盘 `1.161`；`1.161/1.141 = 1.01753`，与现有 `adj_factor_etf`
的 `1.017528` 一致。**`pre_close` 是 3 位小数的除权参考价，直接取它比用 2 位小数的
`pct_chg` 反解精度高一个量级**（两种口径对 212 行基准的误差：0.0000% vs 0.0029%，且后者产生 29 行幽灵事件）。
**硬限制（源侧，不可修）**：ETF ext 的 `pre_close` 在 **2026-07-01 之前填充率 0.1%**
（2015–2025 全列非空率 0.0%），LGDB 源同样不给（`日k:510300:20200615` → `pre_close/pct_chg` 全 null，
`日k:510300:20261030` 才有值）。所以**2026-07-01 之前的 ETF 前复权是已知缺口**，
只能在字典里登记 `known_gap`，不能靠反推补。

### B3 治理（3~4 人日）

| # | 对应 | 改哪里 | 怎么改 | 验收 | 工时 |
| :-: | :--- | :--- | :--- | :--- | :-: |
| R9 | D6/M9 | 新增 `backend/app/services/schema_registry.py` | 每表登记「列名+类型+顺序」；写前归一，读后断言；CI 全分区扫描 | schema 变体数 = 每表 1 | 1.5 |
| R10 | M3/M1/M2 | `data_integrity.py:166` | 加覆盖比对（当日 symbol vs 可得分母）+ schema 漂移 + 跨表差集，三类问题 | 人为删 10 个 symbol 能报出来 | 1.0 |
| R11 | P1-5/M8 | 能力矩阵 | 拆 `capable / scheduled / landed`，`landed` 由磁盘探测 | 无数据时 `available=false, reason=never_pulled` | 0.5 |
| R12 | M4/M10 | `docs/scripts/gen_data_dict.py` + 4 份文档 | 扩到 26 张表 + 三种布局 + 分区范围；修 `ext_data/n` → `ext_market_mood`、N004/N005/N006 口径 | 字典表数 == 磁盘表数 | 1.0 |

## 4. 优化方案（架构级，三个设计）

### 4.1 数据契约层：一张 registry 管所有表

现在"表定义"散在 5 处：`lgdb_schema.py`（源侧）、`lgdb_daily_ext_backfill.py::SCHEMA`（落盘）、
`indicators/pipeline.py::_COLUMN_LABELS`（展示）、`docs/data-dictionary.md`（文档）、
`gen_data_dict.py::TABLES`（生成器）。五份互不校验，N1 就是产物。

**做法**：`schema_registry.py` 作为唯一真源，其余四处**从它生成或断言它**。
每条登记 6 个字段：`columns`（名/类型/顺序）、`source`（谁写）、`write_semantics`（merge/overwrite）、
`dedup_key`、`coverage_denominator`、`known_gaps`。
`gen_data_dict.py` 直接消费它 → 文档永不漂移。

### 4.2 质量三指标：coverage / freshness / consistency

每张日频表收盘后算三个数，进 `/api/data/status`：

- **coverage** = 当日落盘 symbol / 可得分母（维表 − 退市/停牌/占位白名单）
- **freshness** = 最新分区日期 vs 目标交易日
- **consistency** = 该表定义的勾稽通过率（如 `|close/pre_close-1-pct_chg|` 非除权日 < 0.05pp）

阈值分级（建议，需拍板）：A 级 coverage ≥ 99% 硬失败、B 级 ≥ 95% 告警、C 级只记录。

### 4.3 分层：只做逻辑分层，不动物理目录

`ods`（源原样落盘：ext_daily / kline_*）→ `dwd`（标准化：enriched）→ `dws`（派生：mainline/regime）。
**物理路径不改** —— 26 张表迁目录的收益远小于风险（所有脚本、API、测试都硬编码路径）。
分层只写进 registry 与字典，给未来新增表定规矩。

## 5. 明确不做（防范围爆炸）

1. **不迁目录、不改表名**（成本 >> 收益）。
2. **不重算 6492 个 8 列历史分区**：只保证近 3 年 + 读侧一律 `select` 具名列；老分区留给"真要用再说"。
3. **不为涨停明细那 3.7% 建第二张表**（2026-11-02 用户已拍板）。
4. **不做全市场净值**，除非先解决源（N2）；现有 15 只观察池够 S10 用。
5. **不动 `flush_live_daily_asset`**（盘中覆写路径），写语义白名单先只做"检测+告警"，不拦。

## 6. 排期与依赖

```
第 1 天   R1（mood 映射+回补 250 日）  R3（失败清单）  R4（状态口径）
第 2 天   R2（ref_close）              预算内的回归测试
第 3-4 天 R10（覆盖守卫）→ 让 R6/R8 的缺口自动可见
第 5-6 天 R5（ETF 复权反推）→ R6（ETF 丢品重试）→ R8（指数分母）
第 7 天   R7（表边界）
第 8-9 天 R9（schema registry）→ R12（字典生成器）
第 10 天  R11（能力三态）
```

依赖关系：`R10` 不依赖任何数据修复（先做能立刻抓到 D1/D2/D3）；
`R5` 依赖 `R2` 的 `ref_close`（反推公式用得到）；
`R9` 是所有后续新增表的门禁，必须在自己造新表之前落地。

## 7. 需要你拍板的 4 件事

1. **A 级数据范围**：哪些表必须"当日 100%"？我的建议是 `kline_daily` / `kline_etf_daily` / 两张 enriched。
2. **mood 回补范围**：1703 个全回补，还是只 250 日？
3. **ETF 复权口径**：接受 R5 的"反推因子"（精度 ±0.005%），还是必须等事件源？
4. **净值扩容**：是否要全市场 ETF 净值（要多一个 eastmoney 采集任务，约 2269 只/日）。

## 8. 方案验证记录（2026-11-05 实跑，脚本在 `/tmp/verify_*.py`）

> 本节是"方案能不能用"的证据，不是推测。三条主修复全部先在真实数据上跑通，再谈改代码。

### 8.1 R1 mood 三列：用 54 个交易日全市场判定做基准

判据：把 summary 各键与「本地全量日K + 理论涨跌停价」算出的
**收盘涨停 / 收盘跌停 / 盘中触板**做平均绝对误差（MAE，单位：只）。

| 候选 | 对比对象 | MAE | 结论 |
| :--- | :--- | ---: | :--- |
| `N005` | 收盘涨停 | **0.69** | ✅ 就是涨停家数 |
| `N006` | 收盘跌停 | **1.07** | ✅ 就是跌停家数 |
| 明细 `count(limit_type==3)` | 触板 − 收盘涨停（即炸板） | **1.13** | ✅ 就是炸板 |
| 明细 `count(limit_type==1)` | 收盘涨停 | 2.15 | 可用，但比 N005 差（同花顺全市场口径更全） |
| `N004` | 盘中触板 | 48.94 | ❌ 语义不明，**不要用** |

**修正后的落地值**（11-05）：`limit_up=86`、`limit_down=0`、`broken=49`
（现落盘是 77 / 86 / 0，涨停少 9 只、跌停多 86 只、炸板归零）。

**过程中的一次自我纠错**：中间一版脚本用两次独立 `group_by` 的结果 `zip` 取值，
把 `limit_up`/`limit_down` 配错了位，一度得出"18/57 天明细标签被对调"的错误结论。
改成从同一个 grouped frame 取两列后，明细与本地判定只差 2.15 只 ——
**明细没问题，是脚本按位置对齐踩了 AGENTS.md 里点名的那个坑**。这条也说明 R9（schema/列序契约）必须做。

### 8.2 R2 `ref_close`：用两套独立口径对打

恒等式：`close/(1+pct_chg/100)` 应当等于 `adj.prev_close / adj.ex_factor`（除权日的交易所参考价）。

| 日期 | 除权事件行数 | max 偏差（元） | 中位偏差（元） |
| :--- | ---: | ---: | ---: |
| 2026-10-19 | 16 | 0.0094 | 0.0002 |
| 2026-10-20 | 17 | 0.0294 | 0.0006 |
| 2026-11-05 | 6 | 0.0098 | 0.0002 |
| 2025-06-16 | 38 | 0.3413 | 0.0001 |

→ 三条近期日期误差 ≤ 0.03 元、中位 0.0002 元，**公式可用**。
2025-06-16 的单点 0.34 元来自 `688019` 这只老异常（`adj` 与 `pct_chg` 历史口径不一致），
应作为"已知脏点"记入字典，不要因此否定整体方案。

### 8.3 R5 ETF 复权因子反推：用现有 212 行事件表做基准

| 指标 | 结果 |
| :--- | :--- |
| 基准事件 | 212 行 / 189 只（2026-07-01 起） |
| 命中 | **190 / 212（89.6%）** |
| 命中行相对误差 | 中位 **0.0029%**，仅 2 行 > 0.5% |
| 未命中 22 行 | **全部是 ext 当天缺该 symbol**（即 D1 丢品种），不是公式问题 |
| 覆盖率增益 | 189 只 → **2022 只**；起点 2026-07-01 → **2024-08-20** |

**两个 >0.5% 的离群**：`159332`（反推 1.0337 vs 基准 1.0082）、`159355`（1.0279 vs 1.0192），
疑似份额折算日。**结论**：R5 可用，但要加两道闸 ——
①反推因子落在 `[0.5, 2]` 之外或单日跳变 > 5% 的进人工复核清单，不自动落库；
②覆盖率增益依赖 ext 完整度，所以 R5 必须排在 R6/R7（补 ext 缺口）之后或同时上线。

### 8.4 未验证的部分（如实说明）

- **R3 失败清单日志**：属于纯日志改动，无法在不跑管道的条件下验证；
- **R4 状态口径**：只是把分母从维表换成落盘数，算术上确定，未做前端联调；
- **R6/R8 的重试与分母调整**：需要连续 5 个交易日观察才能验收，本次只验证了差集可算。

## 9. 执行记录（2026-11-05 21:00~21:40）

### 9.1 代码改动清单

| 文件 | 改动 | 说明 |
| :--- | :--- | :--- |
| `scripts/ops/eltdx_gateway.py` | `market_mood()` 改映射 | `limit_up←N005`、`limit_down←N006`、`broken←明细派生`；N004 不再落库 |
| `backend/tests/test_eltdx_gateway_contract.py` | 改断言 + 新增 1 个用例 | 断言 49/86/0；新增"炸板由明细派生"用例 |
| `backend/app/price_limits.py` | 新增 `exchange_ref_close()` / `polars_exchange_ref_close()` | 统一"除权参考价"口径，避免各调用方各算一套 |
| `backend/tests/test_price_limits_ref_close.py` | 新增 5 个用例 | 锁死 `pre_close ≠ ref_close` 的语义（688610 除权日 28pp 反例） |
| `backend/app/services/intraday_persist.py` | `_fetch()` 增失败清单日志 | 截断 50 只 + 总数 |
| `backend/app/plugins/fuyao/provider.py` | `get_index_daily()` 失败改记 symbol 列表 | 从 `failed += 1` 改为 append |
| `backend/app/api/data.py` | 新增 `_symbols_in_latest_partition()`；日K/ETF 覆盖改落盘口径 | 日K、enriched、ETF 三处；新增 `symbols_expected` |
| `backend/app/services/etf_adj_factor_derive.py` | 新增模块（dry-run 默认） | 反推 ETF 复权事件 + 人工复核清单 |

### 9.2 数据改动

| 数据 | 改动 | 备份 |
| :--- | :--- | :--- |
| `data/ext_data/ext_market_mood/timeseries/date=*`（1703 个分区） | 三列按实测口径重排；`broken` 由 `ext_limit_board` 逐日重算 | `data/backup-staging/ext_market_mood-before-r1-20261105.tar.gz` |

### 9.3 验证命令与结果

```bash
# 单元/集成（受影响的 10 个测试文件）
cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet \
  --with pytest --with pytest-asyncio python -m pytest \
  tests/test_price_limits.py tests/test_price_limits_ref_close.py \
  tests/test_eltdx_gateway_contract.py tests/test_intraday_persist_etf.py \
  tests/test_fuyao_provider.py tests/test_data_status_*.py \
  tests/test_limit_signals_no_price_limit.py -q
# → 183 passed

# 全量回归
cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet \
  --with pytest --with pytest-asyncio python -m pytest tests -q
# → 4616 passed, 8 skipped, 1 xfailed（258.74s）

# 线上：网关口径
curl -s "http://127.0.0.1:8775/market-mood?date=20261105"
# → {"limit_up":86,"limit_down":0,"broken":49,...}

# 线上：覆盖口径（需会话 cookie）
curl -s -H "Cookie: tf_session=$TOKEN" http://127.0.0.1:8888/api/data/status
# → daily 5570/5890, etf_daily 2182/2269
```

### 9.4 未做（刻意留白）

1. **R5 未落库**：188 行需人工判断（47 个因子跳变 >5%，多为份额折算），
   盲写会把 ETF 前复权序列改坏；
2. **没有给 `kline_daily_ext` 加 `ref_close` 列**：实测确认它可由
   `close/(1+pct_chg/100)` 精确重建（中位偏差 0.0002 元），加列会让 9600 个分区
   再多出第 3 种 schema（D6 已有 2 种），**用函数而不是加列**才是正确取舍；
3. **没有改 `instruments.limit_up/limit_down`**：理论价与 eltdx 权威价 526 只 0 差异，
   补权威价属于"锦上添花"，排在 R6 之后。
