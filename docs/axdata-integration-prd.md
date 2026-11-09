# AxData 接入 TSP 数据源体系 · 简单 PRD

## 1. 项目信息

| 项 | 内容 |
| --- | --- |
| 文档 | 简单 PRD（无竞品分析，用户未要求） |
| 语言 | 中文 |
| 项目名 | `axdata_integration` |
| 编程语言/框架 | 本次为**后端与数据侧**改造：Python（FastAPI + Polars）；前端只用现有设置页，**不新增页面** |
| 作者 / 日期 | 许清楚（PM） / 2026-11-08 |
| 关联仓库 | `/Users/admin/projects/tsp`（消费方 v0.3.33）、`/Users/admin/projects/axdata`（供应方） |

**原始需求复述**：TSP 现在对接的 fuyao 实时数据不全。用户已把 stockdb(LGDB) 历史数据接入 AxData，希望把 TSP 里的 LGDB 换掉、改用 AxData，并把 AxData 作为一个数据源加进 TSP。

## 2. 背景与问题（已复核）

当前生效路由（`data/user_data/preferences.json`）：daily / adj_factor / realtime / financial → `fuyao`；minute / full_minute → `lgdb`。

| # | 问题 | 技术根因 | 用户可感知的后果 |
| --- | --- | --- | --- |
| P-1 | **实时数据不全** | `realtime` ← fuyao，快照只含股票，不含 ETF/LOF。ETF/LOF 盘中价目前只在 `backend/app/api/s10_premium.py` 里临时打 `qt.gtimg.cn`，**不是 provider 能力**，其他页面/接口拿不到 | 盘中看 ETF/LOF 报价要靠页面私有旁路，越出这个页面就是空 |
| P-2 | **历史口径分裂、链路重** | `minute`/`full_minute` ← lgdb，同时存在 `:7899` 直连与 `:3021` 桥两条事实；后端 **30 个文件**引用 lgdb | 端点/失败模式两套，排障要先判断走的是哪条 |
| P-3 | **已知语义错配** | `full_minute` 指向 lgdb 语义不匹配，**当日恒空**（`docs/agent-facts.yaml`） | 盘中全量分钟落盘实际拿不到当日 |
| P-4 | **数据源不可统一治理** | 每个源各自硬编码端点与重试 | 换源/回退无统一开关，只能改代码 |

**关键判断（影响 P1 风险等级）**：AxData 的 `daily`/`minute`/`adj_factor` **就是从 LGDB 采下来的**（`axdata/docs/stockdb-integration.md`，`source='lgdb'`）。所以 P1「替换 LGDB」是**同源换访问路径**，不是换数据 —— 覆盖范围零回退，主要收益是链路统一 + 可切换 + 消掉 `full_minute` 错配。真正**增量**价值在实时（P-1）。

## 3. 产品目标（3 个，正交）

- **G-1 实时补全**：TSP 的 `realtime` 能力能返回**全品种**（股票 + ETF/LOF）盘中报价，不再依赖页面私有旁路。
- **G-2 历史统一**：日K / 分钟K / 复权因子走同一个 AxData 入口，消掉 lgdb 的端点二义性与 `full_minute` 语义错配。
- **G-3 可切换、可回退**：AxData 成为**并列可切换数据源**，任一路由可一键切回原源；AxData 不可用时明确降级，不白屏、不 500。

## 4. 范围与非目标

| 做 | 不做（本次明确排除） |
| --- | --- |
| 新增 `axdata` 数据源插件（`plugin.yaml` + `provider.py`），按现有插件机制自动注册 | ❌ 迁移 TSP 的 canonical 表结构 / 改写 parquet schema |
| 至少一个真实数据集端到端可用（建议 `daily`） | ❌ 改前端页面布局或新增设置页（复用现有能力矩阵卡片） |
| `realtime` 支持 ETF/LOF（解决 P-1） | ❌ 动 S10 溢价参数、策略参数、回测口径 |
| 不可用时回退到原源 / 明确降级 | ❌ 一刀切删除 30 个 lgdb 调用点（只收敛、不删除） |
| 替换 lgdb 为 `minute`/`full_minute` 路由（带回退开关） | ❌ 让 AxData 写入 TSP 的 `data/` 目录（两库物理隔离，见 `stockdb-integration.md` 第七节） |
| AxData 服务常驻 + 自启 + 健康探针 | ❌ 用 AxData 的 `每日板块/概念/大盘/情绪`（历史仅 5 天，不可用） |

## 5. 用户故事

- **US-1（盘中全品种）**：作为盯盘用户，我希望在盘中的自选/看板里看到 ETF、LOF 和股票的实时报价，这样我不用为看 ETF 单独打开 S10 页面、也不用接受「ETF 现价为空」。
- **US-2（历史统一取数）**：作为策略使用者，我希望日K/分钟K 都从同一个数据源取，这样出问题时只需排查一个入口，而不是先判断走 `:7899` 还是 `:3021`。
- **US-3（全量分钟不再恒空）**：作为盘中全市场分钟落盘的使用者，我希望 `full_minute` 在当日真的有数据，而不是每天静默返回空。
- **US-4（故障不白屏）**：作为使用者，当 AxData 服务挂掉时，我希望页面显示「数据源不可用/降级中」而不是白屏或 500。
- **US-5（可自主切换）**：作为运维者，我希望在设置页把某一能力从 `axdata` 切回 `fuyao`/`lgdb`，无需改代码或重启服务。

## 6. 需求池（共 14 条：P0 6 / P1 5 / P2 3）

### P0 — Must have（本期必须）

| ID | 需求 | 说明 / 可测点 |
| --- | --- | --- |
| R-01 | AxData 作为**可切换数据源**接入 | 新增 `backend/app/plugins/axdata/`，含 `plugin.yaml`（`datasets` 声明能力）+ `provider.py`；由现有插件扫描机制自动发现，**不改** `data_providers/capabilities.py` 与 `registry.py` |
| R-02 | 至少一个数据集**真实可用** | 建议 `daily`：任取一标的，TSP 经 AxData 取到的行数/日期范围与该标的在 AxData `core.daily` 侧一致（见 AC-1） |
| R-03 | 能力矩阵正确反映可用性 | 设置页 `/api/settings/capability-matrix` 中 `axdata` 出现在已声明能力的 `candidates`，`usable` 与实际一致；未就绪（服务不通）时进 `pending` 并带原因 |
| R-04 | **回退开关** | 任一能力可从 `axdata` 切回原源，切换后立即生效；保留 lgdb/fuyao 路径**不删除** |
| R-05 | **不可用时明确降级** | AxData 停服时，相关端点返回明确的降级结构/错误码（含 `source=axdata`、可读原因），**不返回 500、不返回静默空表** |
| R-06 | 单位与口径对齐（防脏数据） | 落库/出参前显式换算：`vol` 统一为**手**；`realtime.change_pct` 由**百分数 → 小数制**；`ts_code` 后缀判定北交所优先（920/43/83/87/88 → `.BJ`，5/6/9 → `.SH`，其余 `.SZ`） |

### P1 — Should have（本期做完 P0 后接续）

| ID | 需求 | 说明 |
| --- | --- | --- |
| R-07 | `minute` 路由替换为 AxData | 消费 AxData `core.minute`；保留切回 lgdb 的开关（R-04） |
| R-08 | 修复 `full_minute` 语义错配 | 换源后 `full_minute` 当日**非空**；不能测出「当日恒空」即视为未达标 |
| R-09 | `realtime` 支持 ETF/LOF | 用 AxData 的 ETF 快照接口覆盖 ETF/LOF，替换 `s10_premium.py` 的 gtimg 私有旁路；S10 参数不变 |
| R-10 | `adj_factor` 路由为 AxData | 复权因子取 AxData `core.adj_factor`（**累积**因子，直接用作 `adj_factor`，不得再乘单事件比值） |
| R-11 | lgdb 调用点收敛 | 30 个引用点收敛到统一适配层（对应 `services/lgdb_endpoint.py` / `lgdb_fetch.py` 的既有定位），**不做一次性物理删除** |

### P2 — Nice to have

| ID | 需求 | 说明 |
| --- | --- | --- |
| R-12 | `financial` 视图评估 | AxData 现无稳定 financial core 表 → 本期不接，登记为后续评估 |
| R-13 | `sector_member`（板块成分）接入 | AxData 已有 93,514 行板块成分，可作为 TSP 板块维度的补源 |
| R-14 | AxData 数据新鲜度展示 | 在数据状态处展示 AxData 各表 `max(trade_date)` 水位，便于发现「上游没同步」 |

## 7. 关键决策点（待架构师拍板，PM 不代拍）

### D-1 AxData 接入模式（**首要**）

| 候选 | 形态 | 优点 | 约束 / 风险 |
| --- | --- | --- | --- |
| **A. 常驻 HTTP 服务** | TSP provider 打 `POST /v1/query`（body: `table`/`fields`/`filters`/`start_date`/`end_date`/`limit`）+ `POST /v1/request/{iface}` 取实时 | 契约稳定、与 AxData 官方语义一致；TSP 不依赖 AxData 内部实现；跨机可复用 | AxData API **当前未运行**（8666/8667 均 502），必须先解决常驻+自启；多一跳网络与序列化开销；`/v1/query` **只读已入库数据，不能取实时**，实时必须走 `/v1/request/*` 另一条路 |
| **B. provider 进程内直读** | 直接读 AxData 的 parquet / DuckDB（`data/core/table=*/`） | 零网络跳、无服务可用性依赖、大范围扫描最快（daily 2,000 万行/646MB，minute 7.25 亿行/7.7GB） | 与 TSP 进程耦合，AxData 布局变更即破坏；两库物理隔离约定被打破；实时仍拿不到（实时不入库） |
| **C. 复用 `:3021` 桥模式** | 仿 lgdb bridge 再写一个 AxData 桥 | TSP 侧改造量最小 | **不推荐**：等于把「端点二义性」问题复制一遍，且新增一个不在任一仓库内的进程（当前 3021 桥代码就不在本仓库，是已知维护痛点） |

**产品侧倾向（供决策，不拍板）**：**P0 走 A，B 作为 P1/P2 的性能备选**。理由：本期的核心价值是「可切换 + 可回退 + 可观测」，A 最容易做到「服务挂了能明确降级」（R-05），也最符合用户「把 axdata 添加到 tsp」的原话。若 P1 发现分钟K 大范围扫描被 HTTP 拖慢，再评估对 `minute` 单向走 B。

### D-2 实时数据的通道选择

`/v1/query` 明确不覆盖实时（设计红线：查询链路不请求第三方源）。可选：① `POST /v1/request/{iface}` 按需直取；② WS `/v1/stream/{stream}` 订阅；③ TSP 侧加一层短 TTL 缓存再对外。
**PM 关注点**：现网有 `realtime_refresh_interval=60` 与 SSE 刷新机制，必须保证不把上游打成高频轮询（AxData 文档要求热循环用 `session` 而非短连接）。

### D-3 口径映射层的归属

`ts_code` ↔ TSP `symbol`、`vol` 手/股、`change_pct` 百分数/小数、`amount` 元/千元 —— 这四组映射放在 **provider 内**（推荐，单一出口、可单测）还是放在各 service 调用点。PM 只要求：**有且只有一个地方做换算，且可被测试覆盖**。

## 8. 技术规范要点（已复核，供架构师引用）

**TSP 侧注册点（已读代码确认）**：`plugins/*/plugin.yaml` 被自动扫描（`data_providers/custom/loader.py`），清单字段 `name` / `display_name` / `runtime` / `entry` / `check` / `datasets` / `api_key_env`；`datasets` 即能力声明，`capabilities.py` 的 `build_capability_matrix` 直接据此生成 candidates。**结论：新增源只需加目录 + 清单 + provider，`capabilities.py`、`registry.py` 无需改动。** provider 契约见 `data_providers/base.py`：`get_instruments` / `get_daily` / `get_adj_factors` / `get_minute` / `get_realtime` / `get_depth_batch`；**明确失败必须抛 `ProviderRequestError`，不得转成「成功的空表」**（这条直接对应 R-05）。

**AxData 侧字段口径（已读 `schema.md` 确认，禁止凭字段名推断）**：

| AxData | 语义 | 到 TSP 的换算 | 状态 |
| --- | --- | --- | --- |
| `daily.ts_code` / `minute.ts_code` | 统一代码 `000001.SZ` | ↔ TSP symbol，后缀规则与 `symbol_codec` 一致 | 需映射 |
| `daily.vol` / `minute.vol` | 单位见 `vol_unit`，**默认手** | 手 → 直接可用；若 `vol_unit='share'` 需 /100 | 需按行判 `vol_unit` |
| `daily.amount` | 文档写**千元**，但 `stockdb-integration.md` 实测 stockdb/TDX **直接给元** | 必须实测确认后再决定是否 ×1000 | ⚠ **文档自相矛盾，必须实测** |
| `daily.pre_close` | **原始昨收** | 不得当作除权参考价 | 需分流 |
| `ref_close`（派生） | 除权参考价：股票 `close/(1+pct_chg/100)`；基金取 `pre_close` | 沿用既有口径，**基金禁止用 pct_chg 反推** | 沿用 |
| `adj_factor.adj_factor` | **累积**因子（stockdb `cum`） | 直接作为 TSP `ex_factor` 基准，**不得再乘单事件 `mult`** | 需确认 TSP 端期望累积还是单事件 |
| `minute.minute_time` | `HH:MM:SS`，不含日期 | 与 `trade_date` 组合成时间戳 | 需映射 |
| ETF 快照 `change_pct` | **百分数数值**（示例 0.4316 = 0.43%） | 本项目 realtime 契约为**小数制** → `/100` | 需换算（同类坑 fuyao 已踩过） |
| ETF 快照 `volume` / `amount` | 手 / 元（实测 `1,284,560 手 × 100 × 3.025 ≈ 3.88 亿元`，与 amount 吻合） | 手直接可用；元与 TSP 内部一致 | 已核对一致 |

## 9. 风险与待确认

| # | 风险 / 待确认 | 影响 | 处置建议 |
| --- | --- | --- | --- |
| RK-1 | **AxData API 当前未运行**（8666/8667 均 502；launchd 单元 `com.axdata.webconsole` 存在但进程没起） | 走 D-1-A 即整体阻塞 | 先做常驻 + 开机自启 + `/v1/status` 探针，纳入健康检查后再动 TSP |
| RK-2 | **AxData 为 Research-Only 许可**（LICENSE：仅限个人学习/协议研究/非商业，禁止 production service / paid service / redistribution） | TSP 若对外提供服务/共享，引用该库与数据存在许可风险 | **需用户明确确认 TSP 的定位为个人自用**；若涉及对外，本方案需重评为「只借鉴口径、不引代码」 |
| RK-3 | 分钟K 上游**只到 2025-01-02** | 分钟回测早于该日恒空 | 已知硬限制，不填补；在数据状态处显式标注覆盖起点 |
| RK-4 | `每日板块/概念/大盘/情绪` **仅 5 天历史** | 不可用于任何历史分析 | 本期明确不接（见非目标） |
| RK-5 | `daily.amount` 单位文档（千元）与实测（元）矛盾 | 若按文档 ×1000 → 成交额放大 1000 倍，且**静默污染** | P0 必须先做单位实测（AC-2），确认后回写 `schema.md` 或加断言 |
| RK-6 | 复权因子「累积 vs 单事件」两端语义可能不一致 | 复权链指数级放大（stockdb 文档已警示） | P1 前必须用 1 只发生过除权的标的做逐日核对 |
| RK-7 | 实时通道若做成高频轮询 | 打爆上游 TDX 连接 / 触发限流 | 遵守 AxData 的 `session` 热循环约定 + TSP 侧短 TTL 缓存 |
| RK-8 | ETF/LOF 覆盖面差异：TSP 维表 **2,269** 只（ETF+LOF 合并） | AxData ETF 快照对 LOF 的覆盖未验证 | R-09 需实测 LOF（15x/16x/18x）覆盖率，不足则保留 gtimg 兜底 |
| RK-9 | 全市场分钟落盘的写入路径 | rg 未查到 AxData 侧对应的批量日内落盘能力 | R-08 需架构师确认 `full_minute` 由哪条链路供数 |

## 10. 验收标准（可量化、可测试）

| ID | 验收项 | 判定方式 |
| --- | --- | --- |
| AC-1 | 日K 一致性 | 任取 3 只标的（含 1 只北交所、1 只 ETF），经 TSP+AxData 取到的**行数与首末日期**，与该标的在 AxData `core.daily` 上直接查询的结果**完全一致** |
| AC-2 | 单位正确性 | `vol` 抽样 20 行与 AxData 侧 `vol`（手）一致；`amount` 与「收盘价 × 成交量」量级吻合（偏差 < 1%） |
| AC-3 | 能力注册可见 | 设置页能力矩阵中 `axdata` 出现在已声明能力的 `candidates`；`usable` 与真实可用性一致；服务不可用时进 `pending` 且带可读原因 |
| AC-4 | 一键切换 | 在设置页把 `daily` 从 `axdata` 切回 `fuyao`（再切回），两次切换后下一次取数均生效，无需重启 |
| AC-5 | 停服降级 | 手动停 AxData 服务后，TSP 相关端点返回明确降级（含 `source` 与原因），**HTTP 状态非 5xx**，页面不白屏 |
| AC-6 | 实时全品种 | 同一时刻对 10 只股票 + 10 只 ETF + 5 只 LOF 请求 `realtime`，返回 25 条且 `last_price` 非空；ETF/LOF 结果与 `qt.gtimg.cn` 对照偏差 < 0.5% |
| AC-7 | `full_minute` 当日非空 | 交易日 15:05 后触发一次，当日分区行数 > 0（当前恒为 0，这条是回归判据） |
| AC-8 | 无静默空表 | 构造 AxData 明确报错（如非法表名/未就绪），TSP 侧必须抛错或降级，**不得返回「成功的空表」** |

## 11. Open Questions

1. **TSP 的定位**是纯个人自用，还是可能有他人访问？—— 直接决定 RK-2 是否构成阻断。
2. AxData 数据目录与 TSP 同机（`/Users/admin/projects/axdata/data`），是否允许 D-1-B 的进程内直读？还是坚持「两库物理隔离」的既有约定？
3. `full_minute`（全市场当日分钟落盘）期望由 AxData 的哪条链路供数：源端直取、订阅流，还是 TSP 侧自行落盘？
4. AxData 的 `daily` 是否需要保留 `source='lgdb'` 行级追溯透传到 TSP，以便混源时排查？
5. 替换完成后，`docs/agent-facts.yaml` 中 `lgdb.endpoint` / `lgdb.bridge` 两条事实是否保留（作为回退路径）还是标为「非默认路径」？
