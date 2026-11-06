# TSP 数据架构审核报告（2026-11-05 实测）

> 审核范围：`data/` 下全部落地表、6 个数据源的实际能力、字段口径与跨表一致性。
> **本文所有结论都来自实测**（读 parquet / 读日志 / 打数据源），不采信文档描述；每条给出
> 复现方式。文档写错的地方在 §8 单独列出，已在本轮被推翻的旧结论也在 §8。

## 0. 一句话结论

数据**能用但不可信**：三层链路（采集 → 落盘 → 对外声明）都没有"覆盖/口径"校验，
所以 6 个真实缺陷里只有 1 个会在页面上看出来。最致命的三条是
**①市场情绪表三个字段映射错位（1703 个分区全错）**、
**②ETF 复权因子只覆盖 8.3% 标的（前复权价系统性错）**、
**③ETF 日K 每天稳定丢 70~87 只（占分母 3.8%）**，而 `data_integrity` 对这三条**全部无感**（近 10 日扫描返回 0 issue）。

## 1. 审核方法与证据口径

| 手段 | 用在哪 |
| :--- | :--- |
| 逐分区读 `pyarrow` schema | 统计 schema 漂移、列序变化（§4 P1-6） |
| 全量 parquet 聚合 | 覆盖率、`pct_chg` 与 `close/pre_close` 自洽性、边际行（§3、§4） |
| 运行时代码路径复核 | 哪段代码写错、有没有消费方（§4 P0-1/P1-3） |
| 独立数据源对打 | eltdx `daily_price_limits` 对本地理论涨跌停价（§4 P2-5，526 只样本） |
| 服务日志 | 失败计数与失败标的（`data/tsp-stderr.log`） |

**判据**：能在本机复现才算"存在"。仅文档写、代码里找不到路径的，一律记为"文档漂移"。

## 2. 数据源能力矩阵（实测）

| 能力 | fuyao（同花顺 API） | gtimg（qt.gtimg.cn，经 3021） | LGDB（NAS 7899，经 3021） | TickFlow | eltdx（127.0.0.1:8775） | tdxquant |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 股票实时 | ✅ 主用 | ✅ 备用 | ❌ | ⚠️ Free 档 | ⚠️ 仅涨跌停相关 | ⚠️ 五档 |
| 股票日K/复权 | ✅ 主用 | ❌ 无历史 | ✅ 回补源 | ⚠️ | ❌ | ❌ |
| ETF/LOF 实时 | ❌ | ✅ **唯一可用** | ❌ | ⚠️ | ❌ | ❌ |
| ETF 日K 历史 | ❌ | ❌（只能分钟聚合） | ✅ 回补脚本 | ⚠️ | ❌ | ❌ |
| ETF 复权因子 | ❌（日志实证：`fuyao returned no ETF rows`） | ❌ | ⚠️ 仅 2026-07 起 | ⚠️ 只有近期 | ❌ | ❌ |
| 分钟K | ❌ | ✅ 盘中 | ✅ 盘后 | ⚠️ | ✅ 可回补 2016 起 | ❌ |
| 指数日K | ✅ 568/598 | ❌ | ✅ | ⚠️ | ❌ | ❌ |
| 涨停/炸板明细 | ❌ | ❌ | ❌ | ❌ | ✅ 2529 分区，2016-06-01 起 | ❌ |
| 涨跌停**权威价** | ⚠️ 维表字段全 null | ❌ | ❌ | ❌ | ✅ `helpers.daily_price_limits` | ❌ |
| 市场情绪汇总 | ❌ | ❌ | ❌ | ❌ | ⚠️ 有，但字段语义未证实（见 P0-1） | ❌ |
| 财务 | ✅ 声明可用 | ❌ | ✅ | ⚠️ | ❌ | ❌ |
| 净值 | ❌ | ❌ | ✅ | ⚠️ | ❌ | ❌ |
| 交易日历 | ❌ | ❌ | ❌ | ❌ | ❌ | ❌（走通达信日历，独立表） |

**结论**：真正"只有一家能给"的硬依赖有 4 条 —— **ETF 实时/分钟 = gtimg**、
**ETF 历史日K = LGDB 回补脚本**、**涨停明细/权威涨跌停价 = eltdx**、**五档 = tdxquant（当前密钥未配 → 不可用）**。
任何一条断，对应数据无替代。

**能力"不知道"的根因**：能力信息分三处，彼此不校验 ——
`data/capabilities.json` 只登记 TickFlow Free 档的 2 项；
`docs/data-dictionary.md` §一 是手写矩阵；`data/user_data/preferences.json` 是路由选择。
没有"运行时能力注册表"，也没人校验"声明的能力"和"实际落盘"是否一致（→ P1-5）。

## 3. 落地清单：磁盘实际 26 个数据集

`docs/data-dictionary.md` §四 只登记 **17 张**，缺 9 张（与 `docs/todo-inventory-2026-11-05.md` M4 一致）。
以下为实测（`last` = 最新分区日期）：

| # | 数据集 | 布局 | 分区数 | 起 | last | 最新行数 | 备注 |
| -: | :--- | :--- | ---: | :--- | :--- | ---: | :--- |
| 1 | `kline_daily` | `date=*/part` | 6503 | 2000-01-04 | 2026-11-05 | 5570 | 股票原始日K |
| 2 | `kline_daily_enriched` | 同上 | 6503 | 2000-01-04 | 2026-11-05 | 5570 | 含连板/换手 |
| 3 | `kline_daily_ext` | 同上 | 6500 | 2000-01-04 | 2026-11-05 | 5621 | ⚠️ 比 #1 多 101 只（100 只 LOF） |
| 4 | `kline_etf_daily` | 同上 | 5453 | 2004-03-22 | 2026-11-05 | 2182 | 分母 2269 → 缺 87 |
| 5 | `kline_etf_daily_ext` | 同上 | 3105 | 2014-01-15 | 2026-11-05 | 1978 | 比 #4 少 204 只 |
| 6 | `kline_etf_enriched` | 同上 | 5274 | 2005-02-23 | 2026-11-05 | 2182 | |
| 7 | `kline_etf_minute` | 同上 | 445 | 2025-01-02 | 2026-11-05 | 513408 | 仅 2182 只 |
| 8 | `kline_index_daily` | 同上 | 2021 | 2018-07-06 | 2026-11-05 | 568 | 分母 599 → 缺 31 |
| 9 | `kline_index_enriched` | 同上 | 2021 | 2018-07-06 | 2026-11-05 | 568 | 仅 12 个分区有指标列 |
| 10 | `kline_minute` | 同上 | 445 | 2025-01-02 | 2026-11-05 | 1333653 | 5571 只 |
| 11 | `adj_factor` | 单文件 | 1 | 1991-02-26 | 2026-11-05 | 57894 | 5453 只，健康 |
| 12 | `adj_factor_etf` | 单文件 | 1 | **2026-07-01** | 2026-11-04 | **212** | **189 只 / 需 2269 → 8.3%** |
| 13 | `instruments` | 单文件 | 1 | — | as_of 11-05 | 5890 | `limit_up/down` 全 null |
| 14 | `instruments_etf` | 单文件 | 1 | — | — | 2269 | 含 18 只"认购款"占位 |
| 15 | `instruments_index` | 单文件 | 1 | — | — | 599 | 含债券/外汇指数 |
| 16 | `fund_nav` | 单文件 | 1 | 2026-10-14 | 2026-11-04 | 190 | **仅 15 只 × 15 日** |
| 17 | `trading_calendar` | 单文件 | 1 | 2006-01-04 | 2026-12-31 | 5101 | 全是开市日，无休市行 |
| 18 | `mainline_history` | 单文件 | 1 | — | — | 92655 | 主线回算 |
| 19 | `regime_history` | 单文件 | 1 | — | 2026-11-05 | 6503 | 31 列 |
| 20 | `ext_data/ext_limit_board` | `timeseries/date=*` | 2529 | 2016-06-01 | 2026-11-05 | 133 | 84 涨停 + 49 炸板 |
| 21 | `ext_data/ext_market_mood` | 同上 | 1703 | 2019-10-28 | 2026-11-05 | 1 | **三列语义错（P0-1）** |
| 22 | `ext_data/news_feed` | 同上 | 55 | — | 2026-11-04 | 1623 | |
| 23 | `ext_data/news_count` | 同上 | 55 | — | 2026-11-04 | 555 | |
| 24 | `ext_data/ext_gn_ths` | 单文件 `part.parquet` | 1 | — | — | 5586 | 概念成分（`股票代码/所属概念`） |
| 25 | `ext_data/ext_hy_ths` | 单文件 `part.parquet` | 1 | — | — | 5583 | 行业成分 |
| 26 | `dragon_tiger` / `auction_*` | JSON | 12 / 4 / 1 | — | 2026-11-04 | — | 非 parquet |

**没有落地的能力**（源有、TSP 没接）：五档盘口（密钥未配）、`financials`（目录 0 文件）、
指数成分权重、龙虎榜明细（只有 JSON 快照）。

## 4. 问题清单

### P0-1 `ext_market_mood` 的涨停/跌停/炸板三列映射错位

**现象**：表里 11-05 是 `limit_up=77, limit_down=86, broken=0`，但当天明细表是
**涨停 84 / 跌停 0 / 炸板 49**，本地全量日K按理论价判定是**收盘涨停 86 / 收盘跌停 0**。

**证据链**

| 口径（2026-11-05） | 涨停 | 跌停 | 炸板 |
| :--- | ---: | ---: | ---: |
| `ext_limit_board` 明细行（收盘状态） | 84 | 0 | 49 |
| 本地全量日K + 理论涨跌停价 | **86** | **0** | — |
| `ext_market_mood` 落盘值 | 77 | **86** | 0 |
| 上游 raw summary | N004=77 | N005=86 | N006=0 |

→ **N005 = 收盘涨停数（86 对 86），N006 = 收盘跌停数（0 对 0）**，
而 `scripts/ops/eltdx_gateway.py:191-193` 把 N005 当成 `limit_down`、N006 当成 `broken`。
10-30 独立复核同样成立：N005=49 ↔ 本地收盘涨停 49（完全一致）、N006=86 ↔ 本地收盘跌停 88（差 2 只）。

**N004 语义仍未证实**：54 个交易日样本里，N004 与「盘中触板」的 MAE 是 **48.94 只**、
与收盘涨停是 64 只，而 N005 对收盘涨停只有 **0.69**、N006 对收盘跌停只有 **1.07**。
→ **N004 不是任何可用的计数，不要落库。**

**根因**：网关按上游 summary 的"看起来合理"的键序映射，从未与明细行对账。
**影响**：`ext_market_mood` 全部 1703 个分区；
`rg 'ext_market_mood' backend/app` 显示**后端无消费方**（只有健康检查与文档），
所以目前是"表错"，一旦前端/策略接进来就是"页面错"。
**整改**（已用 54 日全市场判定验证，见 `data-remediation-plan-2026-11-05.md` §8.1）
1. `limit_up ← N005`、`limit_down ← N006`（同花顺全市场口径，比明细更全）；
2. `broken ← 明细 count(limit_type==3)` —— summary 里**没有**炸板字段，
   该值与「触板 − 收盘涨停」的 MAE 只有 1.13 只；
3. `N004` 不落库，raw summary 原样存 JSON 供回溯；
4. 加契约测试：`|mood.limit_up − 明细 count(limit_type==1)| ≤ 5` 且
   `|mood.limit_down − 明细 count(limit_type==0)| ≤ 5`（同花顺与明细口径天然差 1~2 只）。
**验收**：11-05 三列 = **86 / 0 / 49**，回补后与本地全市场判定的 MAE ≤ 1.5 只/日。

### P0-2 ETF 复权因子只覆盖 8.3%，ETF 前复权价系统性错

**现象**：`data/adj_factor_etf/all.parquet` 只有 **212 行 / 189 只 / 2026-07-01 起**；
ETF 日K 从 2004-03-22 开始、维表 2269 只。
**证据**：`data/tsp-stderr.log:63583` — `adj_factor 同步部分失败: 1819/2269 标的未获取复权因子, 将保持旧复权价`；
上一行 `63543` — `custom adj_factor provider fuyao returned no ETF rows, falling back to TickFlow`。
**根因**：fuyao 不提供 ETF 复权（返回空），兜底 TickFlow 只覆盖近期，LGDB 的 ETF 复权未接。
**影响**：ETF/LOF 的 `enriched` 前复权价、指标、回测收益在**除权日前后全部错**；
股票侧 `adj_factor` 覆盖 5453 只（健康），所以问题只在 ETF 侧。
**整改**：接 LGDB ETF 复权（先确认 LGDB 有全历史）；无则用"分红/拆分事件 + 净值"自建；
`adj_factor_etf` 补 `source` 列以便溯源（现无 source，出问题无法判断是谁给的）。
**验收**：覆盖 ≥ 99% 且在册 ETF；抽 3 只已分红的 ETF，前复权收盘在分红日连续（无跳空），
并与官方净值累计收益偏差 < 0.1%。

### P0-3 ETF 日K 每天稳定丢 70~87 只，且账面无任何告警

**现象**：`kline_etf_daily` 11-05 = 2182 只，维表 2269 → **缺 87**；
最近 25 个分区并集仅 2202 → **67 只从未出现过**。
**证据**：`data/tsp-stderr.log:62771` — `gtimg ETF 分钟拉取: ok=2197 failed=72`；
每天 14:56~15:33 多轮都是 71~84 只失败；
`backend/app/services/intraday_persist.py:294-301` —— `_fetch()` 其实**返回了** `failed` 列表
（股票分支 `:278-281` 还用它对 buffer 做补齐），但 ETF 分支只取了 `len(etf_failed)` 打日志，
**列表本身被丢弃**，所以"缺哪 87 只"永远查不到。
**根因**：ETF 当日日K由 gtimg 分钟聚合而来，失败的标的当天就没有行，且失败清单不落日志、不落状态。
**影响**：ETF 池每天随机少 3.8%；策略按"当日横截面"排序/选股会漏标的，
回测里表现为"某只 ETF 某天没数据"，且无法事后补齐（不知道缺谁）。
**整改**：失败清单落日志 + 落 `data/pipeline_state`；
失败标的下一轮重试；收盘后与维表做**差集校验**，差集非空则告警并写 `data_integrity` 问题。
**验收**：收盘后 `维表 - 当日落盘` 差集只包含"停牌/退市/占位行"白名单；
连续 5 个交易日缺品数 ≤ 5。

### P1-1 指数日K固定 30 只失败，且分母本身不可得

**现象**：每天 `扶摇指数日K: 30/598 只失败`，落盘 568 只（`data/tsp-stderr.log:63536`）；
维表 599，缺 31。数字完全自洽：`wanted = 599 - 1`（`899050.BJ` 被
`backend/app/plugins/fuyao/provider.py:487` 直接过滤掉）→ 598 − 30 失败 = 568 落盘；
缺失 31 = 30 失败 + 1 只被静默跳过。
**实测缺失清单的性质**（不是随机抖动）：
- 25 只中证/上证系列（`000510 中证A500`、`000985 中证全指`、`932000 中证2000`、`000922 中证红利`…）；
- `899050.BJ 北证50`（fuyao 明确覆盖北交所指数能力缺失）；
- 债券/外汇类：`000013 企债指数`、`000832 中证转债`、`988006/988007/988106/988107 CNT*`。
**根因**：①`backend/app/plugins/fuyao/provider.py:471-528` 失败只 `failed += 1`，**不记录失败 symbol**，
所以"哪 30 只"永远查不到；②`instruments_index` 把**非股票指数**也当成分母。
**影响**：指数类策略（板块轮动、指数增强）缺 5% 标的；覆盖率指标永远 94.8% 且无法解释。
**整改**：①provider 补失败清单日志/返回；②维表加 `is_tradable`/`source_coverage` 标记，
把"fuyao 不覆盖"的指数排除出分母，或改用 LGDB 补；
③给 `899050.BJ` 单独定源（LGDB 或 gtimg）。
**验收**：运行日志能列出失败代码；`当日落盘 / 可得分母` ≥ 99%。

### P1-2 表边界双向不齐：股票表混入 100 只 LOF，又缺 50 只新股

| 方向 | 实测（2026-11-05） |
| :--- | :--- |
| `kline_daily_ext` 有、`kline_daily` 无 | 101 只，其中 **100 只是 `16xxxx` LOF**（160105/160119/161716…），1 只 `002731.SZ` |
| `kline_daily` 有、`kline_daily_ext` 无 | 50 只，含 `920025/920038/920059/920065.BJ` 等北交所新股、`001381/301569/301660/301718.SZ` |
**根因**：`kline_daily_ext` 的 LGDB 端点按"股票+基金"混合口径返回；
新股在 LGDB 侧尚未入表。两个表各拉各的，**没有任何交集校验**。
**影响**：`enriched` 依赖 ext 的 `is_st / turnover`，新股缺 ext → 指标缺；
而 ext 多出的 100 只 LOF 会被误当股票进入"全市场"统计（涨跌家数、涨停统计分母）。
**整改**：ext 落盘时按 `instruments` 白名单过滤（或以 `asset_type` 分流到 ETF 表）；
加"三表 symbol 集合相等"断言（`daily == enriched == ext`），差异进 `data_integrity`。
**验收**：三表 symbol 差集为空；LOF 不出现在股票表。

### P1-3 `data_integrity` 对上述全部缺口无感

**实证**：`scan_recent_integrity(Path("data"), lookback_days=10)` → **`[]`（0 issues）**，
而同一天实际存在：ETF 少 87 只、指数少 31 只、index_enriched 缺 3 列、股票 ext 混 100 只 LOF。
**根因**：`backend/app/services/data_integrity.py:166` `_partition_problem()` 只检查
"目录里有 parquet / 必填列在 / 行非空 / 可读"，**从不比对品种覆盖**，也不比对 schema 是否与上一分区一致。
**整改**：加三类检查（见 §5 H1/H2/H3），并把结果接入 `/api/data/status`。
**验收**：人为删掉一个分区的 10 个 symbol，`data_integrity` 必须报出 symbol 级 issue。

### P1-4 `/api/data/status` 的"覆盖数"是维表数，不是落盘数

**实证**：`backend/app/api/data.py:280-284` 明确 `rows: 0  # 不再查询行数`，
`symbols_covered = _count_instruments_symbols()`（直接读维表 5890）。
**影响**：页面显示"覆盖 5890" = 永远满分，掩盖 P0-3 / P1-1 的每日丢失。
**整改**：`symbols_covered` 改为"当日分区实际 symbol 数"，另加 `symbols_expected`（可得分母）。
**验收**：11-05 页面显示 `5570 / 5859`（扣除退市/停牌白名单），而不是 5890。

### P1-5 能力声明与落地不一致（财务、净值）

| 声明位置 | 声明 | 实际 |
| :--- | :--- | :--- |
| 日志/能力矩阵 | `financial=fuyao usable=True`，`/api/financials/status available=true` | `data/financials/` **0 个文件** |
| 文档 | 基金净值有落地 | `fund_nav` **190 行 = 15 只 × 15 日**（`eastmoney`） |
**根因**：`auto_schedule=False`（财务只支持手动触发），但能力矩阵不区分"可拉"和"已拉"。
**整改**：能力矩阵拆成 `capable` / `scheduled` / `landed` 三态，`landed` 由磁盘探测得出。
**验收**：`/api/financials/status` 在无数据时返回 `available=false, reason="never_pulled"`。

### P1-6 schema 漂移：5 张表多版本，其中 11 个分区**列序变了**

| 表 | 变体数 | 最主流 | 异常 |
| :--- | ---: | :--- | :--- |
| `kline_daily` | 2 | 6492 分区 × 8 列 | **11 个分区（10-22 起）9 列且列序变**：`close` 在第 2 位、`date` 沉底 |
| `kline_daily_ext` | 2 | 6492 × 13 列 | 8 分区 × 16 列（10-26 起，加 turnover/总股本等） |
| `kline_etf_daily` | 3 | 5444 × 8 列 | 6 分区 9 列（带 `source`）、3 分区 8 列但列序变 |
| `kline_etf_daily_ext` | 2 | 3097 × 13 列 | 8 分区 × 16 列 |
| `kline_index_daily` | 3 | 1990 × 8 列 | 19 分区带 `quote_ts`、12 分区列序变 |
| `kline_index_enriched` | 3 | 1990 × 11 列 | 19 分区带 `quote_ts`；**只有 12 个分区（09-16~10-09）有** `turnover_rate / consecutive_limit_ups / consecutive_limit_downs`，**10-12 起永久缺失** |
**影响**：任何按**位置**读列的代码（`pl.read_parquet` 后 `df[5]`、`to_numpy()` 后按 index 取）
在跨分区拼接时会串列。这是仓库 `AGENTS.md` 红线里点名的"polars 按位置对齐"坑，**现状确实存在**。
**整改**：①统一"写前归一 schema"（按 `(symbol, date, ...)` 名字排序落盘或强制列序）；②
读侧一律 `select` 具名列；③加 schema 契约测试：全部分区 schema 必须等于注册表定义。
**验收**：`pyarrow` 全分区扫描，schema 变体数 = 每表 1；`kline_index_enriched` 补齐 3 列并可回算。

### P1-7 `pre_close` 三方口径不一致：除权日必错（最大 28pp）

同一天同一只股票，三个值互不相等（2026-10-19）：

| 标的 | 本地 `kline_daily_ext.pre_close` | LGDB 源 `pre_close` | `close/(1+pct_chg/100)` 反推 | `pct_chg` |
| :--- | ---: | ---: | ---: | ---: |
| `002149.SZ` | **30.06** | 30.01 | 30.01 | -1.00 |
| `688610.SH` | **113.00** | 80.57 | 80.57 | -1.69 |
| `300540.SZ`（2025-06-16） | **22.65** | 16.116 | 16.14 | +0.991 |

**这不是脏数据，是口径不同**：把 `|close/pre_close-1 - pct_chg| > 0.05pp` 的行与
`adj_factor` 当日除权事件做集合比较 —— 10-19 是 **16 行 vs 16 事件、集合完全相等**，
10-20 是 **17 vs 17、完全相等**。`pre_close` 存的是**原始昨收**，`pct_chg` 是按**除权参考价**算的，
除权日两者必然不等。

**影响**：任何直接用 `ext.pre_close` 算涨跌幅/涨跌停价/振幅的代码，在除权日错到 28pp。
`enriched` 不受影响 —— 它用 `raw_close` 序列重建 `_prev_raw_close`（`indicators/pipeline.py:818-833`），
这也是 526 只样本与 eltdx 权威价 0 差异的原因。
**整改**：ext 落盘同时存 `ref_close = close/(1+pct_chg/100)`，字典写清两列差别；不改原列。

### P2-1 维表没有退市/停牌标记，覆盖率分母天然虚高 5.3%

`instruments` 5890 只中，最近 25 个交易日**从未出现**的 314 只里 63 只名字含"退市"、
101 只是 ST（长期停牌）。`instruments_etf` 2269 只里 **18 只名字就叫"认购款"**（不是可交易标的）。
**影响**：任何"覆盖率 = 落盘/维表"的指标都被系统性压低；"全市场涨跌家数"分母也偏大。
**整改**：维表加 `status`（listed/suspended/delisted/placeholder）+ 用"最近 N 日是否出现"反推，
覆盖率分母改用 `status='listed'`。

### P2-2 `trading_calendar` 只有开市日

5101 行 **全部 `is_open=True`**（2006-01-04~2026-12-31）。缺休市行本身不影响"取上一交易日"，
但任何"某天是不是交易日"的判断都会把春节当成非记录日 → `False` 与 `无数据` 混淆。
**整改**：补齐自然日全量并标 `is_open=False`，或改名 `trading_days` 并禁止用 `is_open` 判否。

### P2-3 文档漂移（本次实测到的）

| 文档 | 写的 | 实际 |
| :--- | :--- | :--- |
| `docs/data-structure.md` | 表在 `data/ext_data/n/` | 实际 `data/ext_data/ext_market_mood/` |
| `docs/data-source-landing-map.md` | `n（市场情绪）` | 实际 `ext_market_mood`（端口 `8775` 是对的，以 `scripts/ops/eltdx_gateway.sh` 为准） |
| `docs/data-dictionary.md` §四 | 17 张表 | 磁盘 26 个数据集 |
| `docs/data-dictionary.md` §四 | `n` 的 N004/N005/N006 = 涨停/跌停/炸板 | 语义错（P0-1） |

### P2-4 上游 summary 不稳定（同一日期、同一参数，两次读差 2 倍）

11-05 两次调用 `f10.limit_up_down_list(include_summary=True)`：
第一次 `N010/N012/N014 = 34/16/34`，第二次 `17/8/17`（落盘值是后者）。
涨停数 N004/N005 两次一致。→ **概念热度家数在上游会变**。
**整改**：落盘时同时保存 raw summary（JSON），并记录 `fetched_at`，否则事后无法判断"哪次是对的"。

### P2-5 `instruments.limit_up/limit_down` 全 null —— 但不是准确性问题（本轮纠正）

5890 行两列**全 null**，`as_of=2026-11-05`。所以 enriched 的涨跌停判定全部走**理论价**（`backend/app/indicators/pipeline.py:835-844`）。

**用 eltdx 权威价对打 526 只（含 194 只 ST、308 只北交所、6 只跌停股）：差异 0 只。**
ST 规则也正确：`price_limits.MAIN_BOARD_ST_LIMIT_CHANGE_DATE = 2026-07-06`，
eltdx 对 `603595 ST东尼` 返回 `limit_rule='st_main_10pct'`、`limit_up=29.13`，与本地 26.48×1.1=29.13 完全一致。
→ **理论价可信，此项降级为"数据完整性"问题**：缺的是权威字段，不是错值。

**整改**：维表补权威价（eltdx 分批，实测 20 只/批约 1~3s，全市场需分批 + 缓存）；
补上后 enriched 优先用权威价，理论价只作兜底与对账。

## 5. 一致性保障设计（按"能自动拦住"排序）

**H1 覆盖守卫（最高优先）**：每个日频表收盘后比对 `当日 symbol 集合` `vs` `可得分母`（维表 - 退市/停牌/占位）。
差集非空 → 写 `data_integrity` issue + 日志列 symbol；差集 > 阈值 → 管道标"部分失败"。
这正好补 P0-3 / P1-1 / P1-2 三个洞。

**H2 schema 契约**：每张表注册"列名+类型+顺序"；写前归一，读后断言。
全分区扫描作为测试（`test_schema_contract.py`），漂移即红。

**H3 跨表勾稽（双源对账）**：
| 勾稽 | 判据 |
| :--- | :--- |
| `pct_chg` ↔ `close/ref_close` | 偏差 ≤ 0.05pp（非除权日）；**不能用 `pre_close`**，见 P1-7 |
| `mood.limit_up` ↔ 明细 `count(limit_type==1)` | 完全相等 |
| `is_st` ↔ 名称含 ST | 完全相等 |
| `volume`（股） ↔ `amount/均价` | 同量级 |
| ETF 前复权累计收益 ↔ `fund_nav` 累计净值 | 偏差 < 0.1% |

**H4 写语义白名单**：日频表只允许 `merge/upsert`（按 `(symbol, date)`），
**禁止整分区覆写**（11-04 出现的"2176 行 8 列 → 2109 行 7 列且丢 `source`"就是覆写产物，
且当前代码无路径可复现，说明写入方不可控）。工作区已有的覆写守卫应尽快发布（见 §7）。

**H5 三态能力矩阵**：`capable / scheduled / landed`，`landed` 由磁盘探测，
`/api/data/status` 直接展示 `landed`，杜绝 P1-4/P1-5。

## 6. 数据字典与元数据治理

1. **不要手写**：`docs/scripts/gen_data_dict.py` 已有生成器，扩 `TABLES` 到 26 项，
   支持三种布局（`date=*/part`、单文件 `all/part`、`timeseries/date=*`），并输出**分区起止范围 + 变体数**。
2. **每表必填 6 元数据**：`owner_source`（谁给的数据）、`write_semantics`（merge/overwrite）、
   `dedup_key`、`schema_version`、`coverage_denominator`（分母怎么算）、`known_gaps`。
   现在这 6 项散落在 4 个文档里，且互相矛盾（P2-3）。
3. **口径页单独成文**：把"复权 / 成交量单位（股 vs 手）/ 金额单位 / 涨停判定"四件事写成一份
   `docs/metric-definitions.md`，其他文档只引用不复制 —— 现在的重复描述是漂移源头。

## 7. 优先级路线图

**第 1 批（1~2 天，先止血）**
1. 修 P0-1 网关映射 + 回补 1703 分区 + 契约测试（改动小、影响面最大）；
2. 失败清单落日志：`fuyao/provider.py`（指数）、`intraday_persist.py`（ETF）；
3. `data_integrity` 加 H1 覆盖守卫，接 `/api/data/status`（P1-3/P1-4）。

**第 2 批（3~5 天，补数据）**
4. ETF 复权因子接 LGDB（P0-2）；
5. ETF 失败标的收盘重试 + 差集告警（P0-3）；
6. 维表 `status` + 覆盖率分母换口径（P2-1）；
7. schema 归一 + 契约测试（P1-6）。

**第 3 批（治理）**
8. 能力矩阵三态（P1-5）；9. 数据字典生成器扩到 26 表（P2-3）；
10. 文档漂移修正（`ext_data/n`、端口 8765、N004 语义）；11. ext 边界过滤（P1-2）。

## 8. 本轮推翻的旧结论（文档与初判都有）

| 旧结论 | 实测结论 |
| :--- | :--- |
| "涨停判定退化为理论价 → 涨停判定不可信"（初判 P0） | **不成立**。526 只抽样（含 ST/北交所/20cm）与 eltdx 权威价 **0 差异**；ST 10% 规则正确。降级 P2-5 |
| `docs/data-dictionary.md`：`n` 的 N004/N005/N006 = 涨停/跌停/炸板 | **错**。N005=收盘涨停、N006=收盘跌停；N004 语义未证实（P0-1） |
| "`ext_market_mood` 有 1703 个分区但后端无消费方 → 无害" | 仍应视为 **P0**：任何一次前端/策略接入都会立刻暴露错数，且回补要重跑 1703 天 |
| `docs/data-source-landing-map.md`：`n（市场情绪）` 表名 | 实际表 id 是 `ext_market_mood`，`data/ext_data/n/` 不存在 |

## 附录：复现命令

```bash
# 1. 表清单与覆盖
backend/.venv/bin/python - <<'PY'
import glob, os, polars as pl
for root in sorted({os.path.dirname(p) for p in glob.glob("data/**/date=*", recursive=True)}):
    parts = sorted(glob.glob(os.path.join(root, "date=*")))
    lf = pl.scan_parquet(os.path.join(parts[-1], "part.parquet"))
    print(root, len(parts), os.path.basename(parts[-1])[5:], lf.select(pl.len()).collect().item())
PY

# 2. mood vs 明细 vs 本地判定
backend/.venv/bin/python - <<'PY'
import polars as pl
print(pl.read_parquet("data/ext_data/ext_market_mood/timeseries/date=2026-11-05/part.parquet"))
print(pl.read_parquet("data/ext_data/ext_limit_board/timeseries/date=2026-11-05/part.parquet")
        .group_by("limit_type").len())
PY

# 3. 权威涨跌停价对打（需 scripts/trading/.venv）
scripts/trading/.venv/bin/python -c "
import eltdx; c=eltdx.TdxClient()
print(c.helpers.daily_price_limits(['600519','603595'], trade_date='20261105').rows[:1])"

# 4. 完整性扫描现状（应报 issue，实际返回 []）
cd backend && ../backend/.venv/bin/python -c "
import sys; sys.path.insert(0,'.')
from pathlib import Path
from app.services.data_integrity import scan_recent_integrity
print(scan_recent_integrity(Path('../data'), lookback_days=10))"
```
