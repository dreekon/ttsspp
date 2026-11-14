# 数据消费地图（2026-11-06 实测）

> **用法：接入任何新数据维度前，先在本表查「消费面」。没有消费方就先不做。**
> 直接查不到的那一行，就是还没接完。
>
> 本文只回答一个问题：**这张表的数据，最终出现在哪里？**
> 谁写它、什么时候写，见 [`data-source-landing-map.md`](data-source-landing-map.md)；
> 字段口径见 [`data-structure.md`](data-structure.md)。

---

## 一、判定口径（四态）

| 状态 | 含义 | 判定方法 |
| :--- | :--- | :--- |
| **A 专门消费** | 有页面/因子/策略**硬编码**引用这条链路；改数据会直接改变界面或回测结果 | `rg '<表名>' backend/app/api backend/app/factors backend/app/strategy frontend/src` 有命中 |
| **B 通用可配置** | 走 ext 平台：`/api/ext-data/{id}/rows` 能读、选股器 `ext_columns` 能 JOIN、监控规则能挂字段；但**没有专门页面，要用户手工配才看得见** | 只在 `backend/app/api/ext_data.py` + `frontend/src/components/ext-data/` 出现 |
| **C 仅内部** | 只被服务/任务/健康检查消费，设计上就不展示 | 只在 `backend/app/services`、`backend/app/jobs`、`scripts` 命中 |
| **D 无读方** | 只有写入方，或干脆是空目录/历史遗留 | 只有写入脚本命中 |

> TSP 是**白名单式**消费：数据落盘 ≠ 会显示。只有被上表 A 类链路显式引用，才会出现在界面上。

---

## 二、核心表

### 2.1 行情主链

| 表 | 写入方 | 读方（服务/接口） | 消费面 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| `kline_daily` | fuyao 19:00 管道；gtimg 盘中覆写 | `api/kline.py`、`api/screener.py`、`services/quote_service.py` | 个股K线、选股器、回测、涨停梯队 | A |
| `kline_daily_enriched` | `daily_pipeline` → `compute_enriched()` | `api/kline.py`、`services/screener.py:91`（`api/screener.py:1147` 取 `signal_limit_up`） | Screener、Analysis、Backtest、涨停梯队、Factors | A |
| `kline_daily_ext` | LGDB ext 回补（01:46 起） | `api/kline.py`、`services/price_limits.py` | 前收/复权/涨跌停判定的输入 | A（间接） |
| `kline_minute` | gtimg 盘中 5 分钟 + LGDB 回补 | `api/kline.py`、`api/intraday.py`、`api/ext_data.py` | 分时图、批量分时、盘中监控 | A |
| `kline_etf_daily` | fuyao + gtimg buffer 聚合（`source=gtimg_agg`） | `api/s10_premium.py`、`api/kline.py` | S10 页面、ETF 行情 | A |
| `kline_etf_daily_ext` | LGDB ext 回补 | `services/price_limits.py`、`api/s10_premium.py` | ETF 前收/复权口径 | A（间接） |
| `kline_etf_enriched` | 管道 | `api/s10_premium.py`、`api/data.py` | S10 页面 ETF 指标 | A |
| `kline_etf_minute` | gtimg 盘中 | `api/kline.py` | ETF 分时 | A |
| `kline_index_daily` | fuyao | `api/indices.py`、`api/overview.py`、`api/intraday.py` | Indices 页、Dashboard 大盘 | A |
| `kline_index_enriched` | 管道 | `services/market_overview_builder.py` → `api/regime.py` | Regime 页（情绪周期/状态） | A |
| `adj_factor` / `adj_factor_etf` | fuyao 同步 | `services/kline.py`、`indicators/pipeline.py`、`api/kline.py` | 复权计算（K线口径） | A（间接） |

### 2.2 维表

| 表 | 写入方 | 读方（服务/接口） | 消费面 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| `instruments` | `sync_instruments()`（fuyao） | `api/watchlist.py`、`api/kline.py`、`api/monitor_rules.py`、`api/indices.py`、`api/screener.py` | 自选、选股、监控、梯队、涨跌停判定 | A |
| `instruments_etf` | `sync_etf_instruments()` | `api/data.py`、`services/*` | 数据页覆盖统计、ETF 处理 | A（弱） |
| `instruments_index` | `sync_index_instruments()` | `api/data.py` | 指数覆盖统计 | A（弱） |
| `instruments_ext` / `kline_ext` | 历史 ext 导入 | `tickflow/repository.py:301`（建视图）、`api/ext_data.py:368` | 通用 ext 读取 | B |

### 2.3 派生与业务表

| 表 | 写入方 | 读方（服务/接口） | 消费面 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| `depth5` | 盘中五档采集（`services/depth_service.py` 定版） | `services/depth_service.py`、`services/market_overview_builder.py`、`api/settings.py:654` | 涨停梯队封单/假涨停、监控 | A |
| `dragon_tiger` | akshare / LGDB | `api/market_recap.py` | 复盘页龙虎榜 | A |
| `regime_history` / `mainline_history` | regime 服务 | `api/regime.py:50/315` | Regime 页（历史/主线） | A |
| `auction_snapshot` / `auction_benchmark` | 早盘采集 | `api/abnormal.py` | 异常波动页 | A |
| `screener_results` | — | `api/data.py:732`（仅统计/清理） | **空目录，无业务读方** | D |
| `backtest_results` | `services/backtest.py:396` | `api/data.py:732`（仅统计/清理） | **当前 0 文件；回测结果走 job_store/前端会话** | D |
| `user_trades` | 手动导入（同花顺历史成交） | `api/trades.py` | Trades 页 | A |
| `strategies` | 用户保存 / 种子 | `api/strategy.py`、`api/screener.py`、`api/lab.py`、`api/mining.py` | 策略构建、选股、回测 | A |
| `research` | 因子挖掘 | `api/mining.py`、`api/screener.py`、`api/strategy.py` | 因子研究、候选 | A |
| `paper` | 模拟盘服务 | `api/paper.py`、`api/strategy.py`、`api/monitor_rules.py` | 模拟盘页 | A |
| `ext_pages` | 自定义页 | `api/ext_pages.py` | 自定义页面 | A |
| `job_store` | 调度器 | `api/data.py`、`api/pipeline.py` | 数据页任务卡 | A |
| `financials/`（5 张） | `services/financial_sync.py`（fuyao；**只注册手动同步，无定时任务**，见 `main.py:363`） | `api/financials.py:19`、`backtest/fundamentals.py`、`services/stock_analyzer.py` | 财务页、回测基本面 | A（2026-11-06 16:59 已触发首次全量同步） |
| `pipeline_state` | `jobs/daily_pipeline.py:1479` | `services/pipeline_state.py` | 管道 gating（不展示） | C |
| `trading_calendar` | 通达信日历采集 | `services/trading_calendar.py` | 调度/交易日判定 | C |
| `ai_cache` | AI 结果缓存 | `api/data.py:732`（仅统计/清理） | 无展示 | C |
| `archive` / `backup-staging` | 备份脚本 | — | 灾备 | C |
| `data/eltdx_raw/`（JSONL，非 parquet） | eltdx 网关 `/limit-board`、`/market-mood` 每次取数 | 无读方（运维复盘用） | 上游 summary 原值 + `fetched_at`，用于判断「哪次取数是对的」 | C |
| `pools/` | — | — | **空目录，无引用** | D |

---

## 三、扩展数据（ext_data）——全部 6 张

通用读取：`GET /api/ext-data/{config_id}/rows`（`api/ext_data.py:613`）、
`/schema-all`（`:1663`）；选股器动态 JOIN：`/api/screener/limit-ladder?ext_columns=config_id.field`（`api/screener.py:1123`）；
监控规则字段：`frontend/src/custom/monitor/Page.tsx:151`。

| 配置 id | 写入方 | 专门消费面 | 状态 |
| :--- | :--- | :--- | :--- |
| `ext_gn_ths`（同花顺概念） | fuyao ext 快照 18:40 | 概念分析页（`custom/concept-analysis/Page.tsx:36`）、行业分析、涨停梯队标签（`custom/limit-ladder/Page.tsx:246`）、监控、异常页 | **A** |
| `ext_hy_ths`（同花顺行业） | fuyao ext 快照 18:40 | 同上（行业维度） | **A** |
| `ext_limit_board`（涨停/炸板明细） | eltdx 网关 18:40 | **无页面**；只有 `scripts/ops/premarket_facts.py:266`、`scripts/trading/scripts/system_health_check.py:692` 读它 | **B** |
| `ext_market_mood`（市场情绪） | eltdx 网关 18:42 | **无页面**；只有健康检查 `system_health_check.py:697` | **B** |
| `news_feed`（新闻原文） | Miniflux 导入 22:24 | **无页面**；只被 `build_news_count.py` 聚合 | **B** |
| `news_count`（每股新闻热度） | `build_news_count.py` 22:30 | **无页面、无策略引用**（设计意图是给策略用） | **B** |

---

## 四、"采了但不显示"清单（当前重点）

| 数据 | 体量 | 为什么没显示 | 最小接法 |
| :--- | :--- | :--- | :--- |
| `ext_limit_board` | 2529 个日期分区 / 15 列（涨停原因、封单额、炸板次数、连板数） | 涨停梯队页用的是自算的 `signal_limit_up`/`consecutive_limit_ups`（`api/screener.py:1147`），`ext_columns` 只开放了概念/行业两个字段（`custom/limit-ladder/Page.tsx:246`） | 梯队页加"涨停原因/封单额"列，走现成 `ext_columns` 机制，纯前端+JOIN |
| `ext_market_mood` | 单行/日（涨跌家数、涨停/跌停/炸板、最热概念 Top3） | Regime 页情绪来自 `kline_index_enriched` 自算，没读这张表 | Regime 页情绪卡增加"通达信口径"对照，或作为 `finish` 校验源 |
| `news_count` | 每日每股热度 | 没有任何因子/策略引用 | 接成 `factors/ext_factors.py` 的一个因子，再暴露到选股器 |
| `financials/` | 同步前 0 个 parquet；2026-11-06 17:59 首次落 `income`（44,616 行 / 5,577 只 / 8 期，3.4MB） | 能力**可用**（`status.landed=true`）；`financial_sync` 只注册手动同步（`main.py:363`），全量由 launchd 一次性 job 跑（每表独立子进程 + 1h 超时），单表约 30 分钟 | **已验证**：`/api/financials/income?symbol=600519.SH` 返回 2026Q3（营收 1309.7 亿、净利 667.2 亿）；`status` 显示 `income.rows=44616 / symbols=5577`。balance_sheet / cash_flow / metrics 依次跟进，shares 扶摇无接口 |

> 反例（做对了的）：`ext_gn_ths` / `ext_hy_ths` 同样是 ext 表，但概念分析页、行业分析页、梯队标签、监控规则都显式引用了，所以一点就有用。

### AxData 现在还剩多少价值

财务主表被 fuyao 救活之后，AxData 的剩余价值集中在三处：

| 缺口 | fuyao 现状 | AxData 对应 |
| :--- | :--- | :--- |
| 股本 / 股东 / 分红 | `get_financials("shares")` 直接返回空（"扶摇无股本接口"，`plugins/fuyao/provider.py:1020`） | `stock_share_capital_tdx`、`stock_shareholder_change_plans_tdx`、`stock_dividend_history_tdx` |
| 更长历史 | 缺表按 8 期拉（≈2 年），`_FINANCIAL_HISTORY_PERIODS=8` | 财务三表 103 期（1999-12 起） |
| 公告 / 研报 | 无 | `cninfo_announcements`、`stock_research_reports_tdx`（仍无消费方，暂不做） |

---

## 五、新维度接入 Checklist

接入任何新数据（新源、新表、新字段）前，必须同时满足三条，缺一条就只记「已落盘·未消费」，不占 P0/P1：

1. **消费方**：写明它出现在哪个页面 / 哪个因子 / 哪个策略 / 哪个校验接口，精确到文件。
2. **验收**：能用一条命令或一次点击看到它（页面截图、接口返回、因子回测结果），不能只验"parquet 行数 > 0"。
3. **降级**：源挂了页面显示什么（空态 / 上一交易日 / 标注"源缺失"），不能静默消失。

反面案例：`financials` 页面在、数据空；`ext_limit_board` 数据全、页面不读。两者都不算"接完"。

---

## 六、复现命令

```bash
# 某张表有没有专门消费方（A 类）
rg -l 'kline_daily_enriched' backend/app/{api,services,factors,strategy} frontend/src

# 只有 ext 平台在读（B 类）
rg -l 'ext_limit_board' backend/app frontend/src | grep -v ext_data.py

# 只有写入方和运维脚本（C/D 类）
rg -l 'news_feed' backend/app frontend/src scripts

# ext 表清单与注册状态
for f in data/ext_data/*/config.json; do python3 -c "import json;d=json.load(open('$f'));print(d.get('id'))"; done

# 财务表现状（0 = 页面空）
find data/financials -name '*.parquet' | wc -l
```
