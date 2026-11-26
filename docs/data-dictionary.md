# TSP 数据字典

> **用途**：回答「哪个数据源有什么数据、怎么用」。按**维度/范围**组织，不追求历史深度细节（深度见各源实测备注与 `docs/data-structure.md`）。
> **维护**：字段表由脚本从真实 parquet 自动生成，**不要手改**。改动后重跑 `.tmp_gen_dict.py` 或直接改数据源定义。
> **最后核对**：2026-10-31。
> **2026-11-22 重要变更**：**LGDB 数据源已停用**——`data/data_sources/lgdb.yaml` 已删除、多数 LGDB 采集/分析脚本已停用（文件仍保留）、读服务 `10.10.10.10:7899` 不可达。两融 `collect_margin` 仍依赖 `lgdb_client.py`/`lgdb_writer.py`；`collect_nav_morning.py` 与 `daily_board_review_v6.py` 文件仍在库且仍被现有调度引用，另行处理。
> 本文中所有「LGDB」条目**均属历史记录**，不再代表当前可用的取数通道；现行取数请查 AxData（`127.0.0.1:8666`）与本地 ext 表。
> **唯一例外：两融（`daily_margin`）仍依赖 LGDB**，因为 AxData 16 张表里没有两融。
> **与 `docs/data-structure.md` 的分工**：那份讲「接口怎么调、坑在哪」；本文讲「有什么、怎么用、谁写谁」。

---

## 零、一句话导航

| 你想做什么 | 看哪一节 |
| :--- | :--- |
| 知道某个数据源能提供哪些类别的数据 | §一 数据源能力矩阵 |
| 知道本地某张表有哪些字段、什么单位 | §四 本地数据表字段字典 |
| 知道某个数据该找哪个源要 | §二 数据类别 → 源 反查 |
| 知道几个源之间的差异和坑 | §三 冲突与口径 |
| 知道某源独有的、TSP 还没用的能力 | §五 未落地的空白 |

---

## 一、数据源能力矩阵

TSP 当前接入了 **5 个数据源** + **1 个外部候选**。下表是「**能提供什么维度的数据**」，不是「现在用了什么」。

### 1.1 总矩阵

| 数据类别 | TickFlow | fuyao | LGDB | gtimg | eltdx | tdxquant |
| :--- | :-: | :-: | :-: | :-: | :-: | :-: |
| 股票实时快照 | ⚠️ Free档禁用 | ✅ 主用 | ⚠️ 需服务 | — | ✅ | ✅ 积分 |
| **ETF/LOF 实时价** | ❌ | ❌ 实测 0 条 | ✅ 经桥 | ✅ 桥的主源 | ✅ | ❌ 仅 stock |
| 股票日K | ✅ | ✅ 主用 | ✅ 不复权 | ❌ | ✅ | ✅ |
| ETF/LOF 日K | ❌ | ❌ 硬边界 | ✅ 回补 | ❌ | ✅ | ❌ 仅 stock |
| 指数日K | ✅ | ✅ | ❌ | ✅ | ❓ | ❌ 仅 stock |
| 分钟K | ✅ | ❌ | ✅ 主用 | ✅ 盘中 | ✅ | ✅ |
| **五档盘口** | ❌ | ❌ | ❌ | ❌ | ✅ | ✅ 积分 |
| 除权因子（股票） | ✅ | ✅ 主用 | ✅ | ❌ | ✅ | ✅ |
| **除权因子（ETF）** | ❌ | ❌ | ✅ **口径B** | ❌ | ❓ | ❓ |
| **估值（PE/PB/市值）** | ❌ | ✅ 快照 | ✅ 15年 | ❌ | ❌ | ❌ |
| **资金流（5档）** | ❌ | ❌ | ✅ 7年 | ❌ | ❌ | ❌ |
| 财务三表 | ✅ 历史 | ✅ 最新8期 | ❌ | ❌ | ✅ 116期 | ❌ |
| **涨停原因** | ❌ | ❌ | ❌ | ❌ | ✅ **独有** | ❌ |
| **逐笔成交** | ❌ | ❌ | ❌ | ❌ | ✅ 2015起 | ❌ |
| **集合竞价过程** | ❌ | ⚠️ 4天快照 | ❌ | ❌ | ✅ 1年 | ❌ |
| 龙虎榜 | ❌ | ✅ | ⚠️ 8天 | ❌ | ❌ | ❌ |
| 北向持仓 | ❌ | ❌ | ❌ | ❌ | ✅ 8期 | ❌ |
| 概念/行业分类 | ❌ | ❌ | ⚠️ 9天 | ❌ | ✅ 题材 | ❌ |
| 新闻流 | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ |  ← 本地 `ext_data/news_feed` 有（非上述源）

图例：✅ 支持 ｜ ❌ 不支持 ｜ ⚠️ 有条件 ｜ ❓ 未验证 ｜ **粗体** = 独有能力

### 1.2 各源定位

| 源 | 类型 | 接入方式 | 当前状态 | 一句话定位 |
| :--- | :--- | :--- | :--- | :--- |
| **TickFlow** | 内置 | SDK `tickflow` 0.1.25 | Free 档 | 兜底源，实时数据被权限锁，日K/复权/财务可用 |
| **fuyao** | 插件 | HTTP REST | ✅ 主用 | 同花顺官方 API，**股票全链路主力**，但硬边界是不给 ETF |
| **LGDB** | 自定义 | 私有 HTTP 协议 | ✅ 主用 | **维度最全的宝藏源**，日k 表 21 字段只用了 9 个 |
| **gtimg** | 隐式链路 | 腾讯公开接口 | ✅ 主用 | ETF 实时/分钟K 的**唯一可行路径**，自身限制多 |
| **eltdx** | 外部候选 | TCP 7709 私有协议 | ⚠️ 仅探针 | **独有维度最多**（涨停原因/逐笔/竞价），但许可证 Non-Commercial |
| **tdxquant** | 插件 | TCP 私有协议 | ❌ 缺 Key | 积分计费，唯一与 eltdx 重合的能力是五档盘口 |

---

## 二、数据类别 → 源 反查

按「你要什么数据」查表，直接看到该找谁。

### 2.1 行情类

| 需求 | 首选 | 备选 | 备注 |
| :--- | :--- | :--- | :--- |
| 股票实时价 | fuyao | TickFlow(付费) | fuyao 盘中只推活跃股，中小盘靠盘后 dump 补 |
| **ETF 实时价** | **gtimg（经桥）** | — | `quote_service._fetch_etf_realtime_via_bridge()`，桥 v1.3.0 起主源即 gtimg |
| 股票日K | fuyao | LGDB | fuyao 给复权价；LGDB 给**不复权**原价 |
| ETF 日K | **AxData 回补脚本** | — | 2005 起，`services/axdata_backfill_lof_etf.py`（2026-11-14 起取代 LGDB 直连） |
| 指数日K | fuyao | gtimg | |
| 分钟K | LGDB 盘后 | gtimg 盘中 | **同一天两个源分工不同时段** |
| 五档盘口 | **未接入** | eltdx / tdxquant | `data/depth5/` 是空目录 |

### 2.2 估值/资金类

| 需求 | 首选 | 存放位置 | 备注 |
| :--- | :--- | :--- | :--- |
| PE/PB/市值 | **AxData `daily` 宽表** | `kline_daily_ext` | 已每日自动写入（`axdata_daily_ext.export_day`，契约在 `kline_ext_schema.py`） |
| 换手率/振幅/量比 | 同上 | `kline_daily_ext` | |
| ST 标记 | 同上 | `kline_daily_ext.is_st` | |
| **资金流 5 档** | **LGDB 资金流表** | ❌ 未落盘 | `data/moneyflow/` 不存在 |
| 两融 | 东方财富 `RPTA_RZRQ_LSHJ`（市场级）/ `RPTA_WEB_RZRQ_GGMX`（个股） | ❌ 未落盘 | 2010-03-31 起 4,041 个交易日；**LGDB `每日两融` 存量已停在 2026-11-05**，别拿它判断断供（2026-11-22 订正，详见 `axdata-gaps-2026-11-22.md` 缺口 3） |

### 2.3 情绪/事件类

| 需求 | 首选 | 现状 | 备注 |
| :--- | :--- | :--- | :--- |
| 涨停/连板梯队 | 本地计算 | ✅ `/api/screener/limit-ladder` | **无原因字段** |
| **涨停原因** | **eltdx** | ❌ 未接入 | 独有，`f10.limit_up_down_list` |
| 龙虎榜 | fuyao | ⚠️ 9 个 json 缓存 | `data/dragon_tiger/` 非结构化（`dragon_tiger()` 已实现，但未落成表） |
| 竞价异动 | fuyao | ⚠️ 4 个 json | `data/auction_benchmark/`（`short_term_benchmark()`） |
| **竞价全过程** | **eltdx** | ❌ 未接入 | `auctions.series`，2025-07-22 起 |
| 新闻热度 | 本地 | ✅ `ext_data/news_count` | 48 个分区 |
| 概念/行业归属 | 本地 | ✅ `ext_data/ext_gn_ths` | 同花顺口径 |

### 2.4 基本面类

| 需求 | 首选 | 现状 | 备注 |
| :--- | :--- | :--- | :--- |
| 财务三表 | TickFlow（历史）/ fuyao（最新） | ❌ **五表全空** | `data/financials/` 0 个 parquet |
| 分红/送配 | LGDB `adj_factor` 表 | ✅ 有明细列 | dividend/bonus/allot |
| 股本变迁 | eltdx `capital_changes` | ❌ 未接入 | |
| 主营构成 | eltdx `business_composition` | ❌ 未接入 | |

---

## 三、冲突与口径（跨源必读）

这一节是**踩过的坑**，不看会写错代码。

### 3.1 复权口径（最致命）

| 源 | `close` 是什么 | 与 TSP 的关系 |
| :--- | :--- | :--- |
| TSP `kline_daily` | 原始价 | 基准 |
| TSP `kline_daily_enriched` | **前复权** | `raw_close` 存原始价 |
| LGDB `日k` | **不复权原价** | = TSP 的 `raw_close` |
| fuyao `daily` | 原始价 | 插件注释明确写「日K(原始价)」 |

**实测**：600519 除权日 2026-06-26，其前一日 LGDB close 1212.10 vs TSP enriched close 1184.08，**比值恒 0.976883 = 1/1.0236639**。

> 🔴 **红线**：绝不能拿 LGDB 的 `close` 覆盖 TSP 的 `close`，否则除权日之前所有 MA/MACD/BOLL 上移 2.37%，15 年历史断层。

#### 3.1.1 「前复权对不对」的验证方法（别用 `close == raw_close` 判）

**`close == raw_close` 只在「最后一个除权事件之后」成立**，拿它当一致性判据会得出相反结论：

| 分区 | 总行数 | `close != raw_close` |
| :--- | :-: | :-: |
| 2026-10-30（末日） | 5570 | **0**（000001.SZ 末次除权 2026-09-24，因子已退化为 1） |
| 2026-10-19 | 5838 | 130 |
| 2021-11-17 | 4695 | 3761 |

末日恰好相等是**设计结果，不是一致性证明**。

**正确判据**：`close == raw_close / prod(ex_factor where trade_date > D)`。实测 2015-06-15 / 2021-11-17 / 2026-10-19 三个跨年代分区，最大相对误差 **0.000000%**。抽查 000001.SZ 2000-01-04：`prod(事件>D)=5.821094` → `1/5.821094=0.1717890`，`raw_close=18.29` → `close=18.29/5.821094=3.1420209`，与磁盘值 3.14202093 吻合。

> ⚠️ `adj_factor.ex_factor` 是**非累积**单次事件因子，前复权要按 `D` 之后所有事件连乘。当累积因子当单次用会得到荒谬的复权价。

#### 3.1.2 `pre_close` 与「前一日 close」的差 ≠ 错

`kline_daily_ext.pre_close` 是**原始昨收**（上一交易日未除权收盘价），不是 `pct_chg` 的分母。除权日直接拿它与 `close` 算涨跌幅会看到偏差：

**实测 2026-10-30**：5520 行可比对，**11 行不相等**（000728/000807/000958/002249/002941/300788/301003/601878/603630/688409 等）。这 11 行**全部**在 `adj_factor` 里有 2026-10-30 的除权事件（派息 0.05~0.887 元）。按 `前收×(1+送股)−派息` 复算后**偏差 0**。

> 判据：`pre_close != prev_close` 时先查当日 `adj_factor`，**别当数据错误**；涨跌幅用 `pct_chg`，或用 `close/(1+pct_chg/100)` 反推交易所参考价，不要用 `close/pre_close-1`。

### 3.2 LGDB 自身矛盾（已验证）

LGDB 的 `close` 是不复权，但源侧 `pre_close` 是**按当日除权调整的参考价**（`pct_chg` 的分母），不是原始昨收。

**实测**：600519 在 20260626，`pre_close=1184.08`（=1212.10/1.0236639）而 `close=1168.63`，官方 `pct_chg=-1.30%`；用 close 链式算得 **-3.59%**，差 2.29 个百分点（正是分红 28.024 元）。

> 🔴 **红线**：**涨跌幅必须用 `pct_chg` 或 `close/(1+pct_chg/100)`，不能拿 close 链式相减；TSP 本地股票 ext 的 `pre_close` 是原始昨收，不要与 LGDB 源侧同名字段混用。**

### 3.3 成交量单位

| 源 | 单位 | 转 TSP（手） |
| :--- | :--- | :--- |
| TSP 本地 | 手 | — |
| LGDB | **股** | ÷100 |
| gtimg（主板/创业板/ETF/北交所） | 手 | 直接用 |
| gtimg（**科创板 688/689**） | **股** ⚠️ | ÷100 |
| eltdx 逐笔 | **手** | 直接用（但乘价算额时要 ×100 转股） |

> ⚠️ 换算方式**不统一**：`plugins/fuyao`、`plugins/tdxquant` 用 `floor(股/100)`；`services/lgdb_*_backfill.py` 用 `round(股/100)`。整百股等价，非整百股差 1 手。

### 3.4 金额单位

`amount`：LGDB / TSP / gtimg 全部是**元**，不换算。

### 3.5 拿不到的硬边界（实测确认，不必再试）

| 边界 | 证据 |
| :--- | :--- |
| **fuyao 拿不到 ETF** | `snapshot_all()` 5578 条全是 3/0/6/8/9 开头，51x/58x/15x/16x **0 条**；`iter_daily()` 硬编码 `if asset_type != "stock": return` |
| **TickFlow Free 档无实时** | 调实时直接抛 `PermissionError: 免费服务不支持实时行情数据` |
| **北交所分钟K 无官方 OHLC** | gtimg `mkline` 返 `m1: []`；桥 `/minute` 返 `{"data": []}`。当日分区有数万行 BJ，但 `source` 全是 `intraday_buffer`（快照合成）<br>**判缺口要看 source 不能只看行数** |
| **LGDB 当日分钟K 盘中为空** | `分钟k:600519:20261026*` → 0 条（盘后才入库） |
| **LGDB 当日键必然不存在** | `日K:<code>:<今天>` 永远返 `[]`，不要硬拼当日键（会白烧 3 次重试） |
| **eltdx 单批 80 只静默截断** | 请求 100/200/400/600 只都只返 80 只**不报错**；1000+ 抛 `ConnectionClosedError` |

### 3.6 eltdx 特有坑

| 坑 | 说明 |
| :--- | :--- |
| `bars.get` **无** 80 上限 | 与 `snapshots` 不同，200 只可行（9677ms） |
| `bars.get` 传列表返回 **dict** 不是 list | 直接 `.bars` 会报错 |
| 单次 800 根上限 | 1600 抛 `ValueError`（这个会明确报错，不静默） |
| `codes.all_a_shares()` 已带前缀 | 返回 `sh688827`，**别再拼前缀**（会得 `shsh688827` 只返 800 只） |
| `shortline_indicators` 单批 **10 只**静默截断 | 请求 15/20/30 都只返 10 只 |
| 集合竞价历史边界 | **2025-07-22**，再往前返空 |
| 涨停原因历史边界 | 近 6 月可行，**超 1 年超时** |

### 3.7 LGDB `vals` 返回顺序（我踩过）

`vals` **按日期升序**返回，`num` 取的是**最早 N 条**。`vals("日k:000001:*", num=5)` 返回的是 2000 年的数据。

> 我第一次探针因此算出「平安银行 PE=40.29、近10年分位 15.6%」，全是错的（那是 2000-2005 年数据）。
> **正确做法**：按年分段 `vals("日k:000001:2026*")` 再自己取末尾。

---

## 四、本地数据表字段字典

> 以下表格由 `docs/scripts/gen_data_dict.py` 从真实 parquet 生成，字段名/类型必须与磁盘一致，**不要手改**。
> 表数 = 磁盘上实际有 parquet 的数据表数（不含 `cache/`、`logs/`、`backup-staging/`、`research/` 等非数据目录）。

### `data/adj_factor/` — 股票复权因子

单文件 `all.parquet`，共 57894 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `trade_date` | Date | 除权发生日 |
| `ex_factor` | Float64 | 除权因子（单事件比值，非累积） |
| `dividend` | Float64 | 每股分红 |
| `bonus` | Float64 | 每股送股 |
| `allot` | Float64 | 每股配股 |
| `allot_price` | Float64 | 配股价 |
| `prev_close` | Float64 | 除权前收盘 |

### `data/adj_factor_etf/` — ETF 复权因子

单文件 `all.parquet`，共 266 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `trade_date` | Date | 除权发生日 |
| `ex_factor` | Float64 | 除权因子（单事件比值，非累积） |
| `source` | String | 数据来源标记 |

### `data/ext_data/ext_gn_ths/` — 扩展数据：同花顺概念归属（快照）

单文件 `part.parquet`，共 5586 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `股票代码` | String | 6 位代码（同花顺原始列） |
| `股票简称` | String | 股票简称（同花顺原始列） |
| `所属概念` | String | 所属概念（可能多值） |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `code` | String | 6 位原始代码 |

### `data/ext_data/ext_hy_ths/` — 扩展数据：同花顺行业归属（快照）

单文件 `part.parquet`，共 5583 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `股票代码` | String | 6 位代码（同花顺原始列） |
| `股票简称` | String | 股票简称（同花顺原始列） |
| `所属同花顺行业` | String | 所属同花顺行业（可能多值） |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `code` | String | 6 位原始代码 |

### `data/ext_data/ext_limit_board/` — 扩展数据：涨停/跌停/炸板明细

分区数 **2529**，范围 `2016-06-01 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 133 行（timeseries）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | String | 交易日 |
| `name` | String | 证券名称 |
| `limit_type` | String | limit_up / limit_down / broken |
| `limit_reason` | String | 涨停原因（通达信） |
| `limit_reason_extra` | String | 涨停原因补充 |
| `industry` | String | 所属行业 |
| `seal_amount` | Float64 | 封单额（元） |
| `limit_time` | String | 首次封板时间 |
| `broken_count` | Int64 | 炸板次数 |
| `board_level` | Int64 | 当前板数 |
| `highest_board_level` | Int64 | 历史最高板数 |
| `consecutive_limit_days` | Int64 | 连续涨跌停天数 |
| `success_rate` | Float64 | 封板成功率 |
| `code` | String | 6 位原始代码 |

### `data/ext_data/ext_market_mood/` — 扩展数据：市场情绪汇总

分区数 **1703**，范围 `2019-10-28 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 1 行（timeseries）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `date` | String | 交易日 |
| `up` | Int64 | 上涨家数 |
| `down` | Int64 | 下跌家数 |
| `limit_up` | Int64 | 涨停价（权威源；≥10000 为「无涨跌停限制」哨兵） |
| `limit_down` | Int64 | 跌停价（权威源；≥10000 为哨兵） |
| `broken` | Int64 | 炸板数 |
| `amount` | Float64 | 成交额（元） |
| `amount_alt` | Float64 | 成交额（备用口径） |
| `hot1` | String | 最热概念 Top1 |
| `hot1_count` | Int64 | Top1 家数 |
| `hot2` | String | 最热概念 Top2 |
| `hot2_count` | Int64 | Top2 家数 |
| `hot3` | String | 最热概念 Top3 |
| `hot3_count` | Int64 | Top3 家数 |

### `data/ext_data/news_count/` — 扩展数据：每股新闻热度

分区数 **56**，范围 `2026-09-03 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 418 行（timeseries）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | String | 交易日 |
| `count` | Int64 | 当日该股新闻条数 |
| `code` | String | 6 位原始代码 |

### `data/ext_data/news_feed/` — 扩展数据：新闻原文

分区数 **56**，范围 `2026-09-03 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 1429 行（timeseries）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | String | 交易日 |
| `published_at` | String | 发布时间 |
| `category` | String | 新闻分类 |
| `feed_title` | String | RSS 源名称 |
| `title` | String | 标题 |
| `url` | String | 原文链接 |
| `summary` | String | 摘要 |
| `hash` | String | 去重哈希 |
| `code` | String | 6 位原始代码 |

### `data/fund_nav/` — 基金净值（单文件）

单文件 `part.parquet`，共 205 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `code` | String | 6 位原始代码 |
| `date` | Date | 交易日 |
| `nav` | Float64 | 单位净值 |
| `acc_nav` | Float64 | 累计净值涨幅（%） |
| `source` | String | 数据来源标记 |
| `created_at` | String | 采集时间戳 |

### `data/instruments/` — 股票维表

单文件 `instruments.parquet`，共 5890 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `name` | String | 证券名称 |
| `code` | String | 6 位原始代码 |
| `exchange` | String | 交易所（SH/SZ/BJ） |
| `region` | String | 地区 |
| `type` | String | 证券类型（股票细分） |
| `listing_date` | String | 上市日期 |
| `total_shares` | Float64 | 总股本（股） |
| `float_shares` | Float64 | 流通股本（股） |
| `tick_size` | Float64 | 最小价格变动单位 |
| `limit_up` | Float64 | 权威涨停价；`as_of == 行情日` 才生效，≥10000 表示当日无涨跌停限制 |
| `limit_down` | Float64 | 权威跌停价；同上 |
| `as_of` | Date | 该行权威字段的取值日（跨日不继承） |
| `status` | String | 状态（tradable/delisted/suspended/placeholder） |
| `is_tradable` | Boolean | 是否可交易（分母口径） |

### `data/instruments_etf/` — ETF/LOF 维表

单文件 `instruments_etf.parquet`，共 2269 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `name` | String | 证券名称 |
| `code` | String | 6 位原始代码 |
| `asset_type` | String | 资产类型（etf/reit/…） |
| `status` | String | 状态（tradable/delisted/suspended/placeholder） |
| `is_tradable` | Boolean | 是否可交易（分母口径） |

### `data/instruments_index/` — 指数维表

单文件 `instruments_index.parquet`，共 599 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `name` | String | 证券名称 |
| `code` | String | 6 位原始代码 |
| `asset_type` | String | 指数类别：`bond` / `equity`（源：axdata `index_basic_exchange.asset_type`；bond 指数 volume 可能为 null，`data_integrity` 对其豁免成交量判据） |
| `status` | String | 状态（tradable/delisted/suspended/placeholder） |
| `is_tradable` | Boolean | 是否可交易（分母口径） |
| `source_coverage` | String | 源覆盖判定（covered/no_recent_data/provider_unsupported） |

### `data/kline_daily/` — 股票日K（原始价）

分区数 **6503**，范围 `2000-01-04 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 5570 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `quote_ts` | Int64 | 行情时间戳（unix 秒） |
| `date` | Date | 交易日 |

### `data/kline_daily_enriched/` — 股票日K + 指标

分区数 **6503**，范围 `2000-01-04 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 5570 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `raw_close` | Float64 | 收盘价（不复权） |
| `raw_high` | Float64 | 最高价（不复权） |
| `raw_low` | Float64 | 最低价（不复权） |
| `turnover_rate` | Float64 | 换手率（%） |
| `consecutive_limit_ups` | UInt32 | 连续涨停天数 |
| `consecutive_limit_downs` | UInt32 | 连续跌停天数 |
| `quote_ts` | Int64 | 行情时间戳（unix 秒） |

### `data/kline_daily_ext/` — 股票日K 扩展（含估值）

分区数 **6500**，范围 `2000-01-04 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 5521 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `pre_close` | Float64 | 原始昨收（不复权；除权日不是 pct_chg 分母，不要用它直接算涨跌幅） |
| `ref_close` | Float64 | 除权参考价：`close/(1+pct_chg/100)`，用于涨跌幅反算 |
| `turnover` | Float64 | 换手率（%） |
| `pct_chg` | Float64 | 涨跌幅（%），官方口径 |
| `amplitude` | Float64 | 振幅（%） |
| `is_st` | Boolean | 是否 ST |
| `vol_ratio` | Float64 | 量比 |
| `total_share` | Int64 | 总股本（股） |
| `float_share` | Int64 | 流通股本（股） |
| `total_mv` | Int64 | 总市值（元） |
| `float_mv` | Int64 | 流通市值（元） |
| `pe_ttm` | Float64 | 市盈率 TTM |
| `pb` | Float64 | 市净率 |
| `volume_hand` | Float64 | 成交量（手） |
| `source` | String | 数据来源标记 |

### `data/kline_etf_daily/` — ETF/LOF 日K（原始价）

分区数 **5454**，范围 `2004-03-22 ~ 2026-11-06`，最新分区 `date=2026-11-06` 共 2180 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `source` | String | 数据来源标记 |

### `data/kline_etf_daily_ext/` — ETF/LOF 日K 扩展

分区数 **3105**，范围 `2014-01-15 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 2076 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `pre_close` | Float64 | 除权参考价（pct_chg 分母；ETF 复权事件可用 close_{t-1}/pre_close 反推） |
| `ref_close` | Float64 | 与 pre_close 同值（ETF 侧口径一致） |
| `turnover` | Float64 | 换手率（%） |
| `pct_chg` | Float64 | 涨跌幅（%），官方口径 |
| `amplitude` | Float64 | 振幅（%） |
| `is_st` | Boolean | 是否 ST |
| `vol_ratio` | Float64 | 量比 |
| `total_share` | Int64 | 总股本（股） |
| `float_share` | Int64 | 流通股本（股） |
| `total_mv` | Int64 | 总市值（元） |
| `float_mv` | Int64 | 流通市值（元） |
| `pe_ttm` | Float64 | 市盈率 TTM |
| `pb` | Float64 | 市净率 |
| `volume_hand` | Float64 | 成交量（手） |
| `source` | String | 数据来源标记 |

### `data/kline_etf_enriched/` — ETF/LOF 日K + 指标

分区数 **5275**，范围 `2005-02-23 ~ 2026-11-06`，最新分区 `date=2026-11-06` 共 2180 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `raw_close` | Float64 | 收盘价（不复权） |
| `raw_high` | Float64 | 最高价（不复权） |
| `raw_low` | Float64 | 最低价（不复权） |
| `quote_ts` | Int64 | 行情时间戳（unix 秒） |

### `data/kline_etf_minute/` — ETF/LOF 分钟K

分区数 **446**，范围 `2025-01-02 ~ 2026-11-06`，最新分区 `date=2026-11-06` 共 509565 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `datetime` | Datetime(time_unit='us', time_zone=None) | 分钟时间戳 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `source` | String | 数据来源标记 |

### `data/kline_index_daily/` — 指数日K

分区数 **2021**，范围 `2018-07-06 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 568 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `quote_ts` | Int64 | 行情时间戳（unix 秒） |
| `date` | Date | 交易日 |

### `data/kline_index_enriched/` — 指数日K + 指标

分区数 **2021**，范围 `2018-07-06 ~ 2026-11-05`，最新分区 `date=2026-11-05` 共 568 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `date` | Date | 交易日 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `raw_close` | Float64 | 收盘价（不复权） |
| `raw_high` | Float64 | 最高价（不复权） |
| `raw_low` | Float64 | 最低价（不复权） |
| `quote_ts` | Int64 | 行情时间戳（unix 秒） |

### `data/kline_minute/` — 股票分钟K

分区数 **446**，范围 `2025-01-02 ~ 2026-11-06`，最新分区 `date=2026-11-06` 共 1256866 行（partition）

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `symbol` | String | TSP 标准代码（如 600519.SH） |
| `datetime` | Datetime(time_unit='us', time_zone=None) | 分钟时间戳 |
| `open` | Float64 | 开盘价 |
| `high` | Float64 | 最高价 |
| `low` | Float64 | 最低价 |
| `close` | Float64 | 收盘价（`*_daily`=原始价；`*_enriched`=**前复权**） |
| `volume` | Float64 | 成交量（**手**） |
| `amount` | Float64 | 成交额（元） |
| `source` | String | 数据来源标记 |

### `data/mainline_history/` — 主线排行历史（单文件）

单文件 `part.parquet`，共 92655 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `date` | Date | 交易日 |
| `kind` | String | 主线分类 |
| `member` | String | 板块/概念成员 |
| `limit_up_count` | UInt32 | 涨停家数 |
| `ge2_count` | UInt32 | ≥2 板家数 |
| `max_boards` | UInt32 | 最高板数 |
| `boards_sum` | UInt32 | 板数合计 |
| `rungs_filled` | UInt32 | 已填梯队档位 |
| `leader_symbol` | String | 龙头代码 |
| `score` | Float64 | 状态得分 |
| `rank` | UInt32 | 排名 |

### `data/regime_history/` — 市场状态/情绪历史（单文件）

单文件 `part.parquet`，共 6503 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `date` | Date | 交易日 |
| `state` | String | 市场状态标签 |
| `score` | Int64 | 状态得分 |
| `limit_up` | Int64 | 涨停价（权威源；≥10000 为「无涨跌停限制」哨兵） |
| `limit_down` | Int64 | 跌停价（权威源；≥10000 为哨兵） |
| `broken_limit` | Int64 | 炸板数 |
| `max_consecutive` | Int64 | 最高连板数 |
| `seal_rate` | Float64 | 封板率 |
| `up_count` | Int64 | 上涨家数 |
| `down_count` | Int64 | 下跌家数 |
| `up_ratio` | Float64 | 上涨占比 |
| `index_pct` | Float64 | 指数涨跌幅（%） |
| `above_ma20_pct` | Float64 | 站上 MA20 占比（%） |
| `total_amount` | Float64 | 全市场成交额（元） |
| `avg_turnover` | Float64 | 平均换手率（%） |
| `avg_pct` | Float64 | 平均涨跌幅（%） |
| `median_pct` | Float64 | 涨跌幅中位数（%） |
| `strong_up_pct` | Float64 | 强势上涨占比（%） |
| `strong_down_pct` | Float64 | 强势下跌占比（%） |
| `profit_score` | Int64 | 赚钱效应分 |
| `speculation_score` | Int64 | 投机氛围分 |
| `resilience_score` | Int64 | 韧性分 |
| `trend_score` | Int64 | 趋势分 |
| `first_board` | Int64 | 首板数 |
| `ge2_count` | Int64 | ≥2 板家数 |
| `ge3_count` | Int64 | ≥3 板家数 |
| `ge5_count` | Int64 | ≥5 板家数 |
| `ladder_completeness` | Float64 | 梯队完整度 |
| `promo_pool` | Int64 | 晋级基数 |
| `promo_rate` | Float64 | 晋级率 |
| `phase` | String | 情绪周期阶段 |

### `data/trading_calendar/` — 交易日历（单文件）

单文件 `all.parquet`，共 5101 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `date` | Date | 自然日 |
| `is_open` | Boolean | 是否 A 股交易日 |
| `source` | String | 数据来源标记 |
| `updated_at` | Datetime(time_unit='us', time_zone=None) | 写入时间戳 |

### `data/user_trades/` — 用户交易流水（单文件，同花顺历史成交）

单文件 `part.parquet`，共 883 行

| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `date` | String | 成交日（**不是**交收日，后者 T+1） |
| `trade_date` | String | 成交日（与 `date` 同值） |
| `code` | String | 6 位代码；资金类流水用 `CASH` 占位 |
| `name` | String | 证券名称 |
| `action` | String | 操作（历史成交写 买入/卖出） |
| `qty` | Float64 | 成交数量（股） |
| `price` | Float64 | 成交均价（元） |
| `amount` | Float64 | 成交额（元） |
| `fee` | Float64 | 手续费合计（佣金+印花税+其他杂费，元） |
| `cash_balance` | Float64 | 资金余额（元） |
| `position_balance` | Float64 | 股票余额（本表无此列，**恒为 0**，不伪造） |
| `market` | String | 交易市场（沪Ａ/深Ａ） |
| `source` | String | 数据来源标记 |
| `updated_at` | String | 写入时间戳 |
| `seq` | String | 流水主键（成交日期+成交时间+成交编号，长度 20~30 位不定） |

---

## 五、未落地的空白（源有、TSP 没接）

这张表回答「还差什么」。按**性价比**排序，不是按数据量。

| 维度 | 源 | 现状 | 落地成本 | 价值 |
| :--- | :--- | :--- | :--- | :--- |
| **资金流 5 档** | LGDB `资金流` | `data/moneyflow/` 不存在 | 低（yaml 已配 `moneyflow` 数据集，缺采集任务） | ★★★ 直接量化「中军」承接 |
| **涨停原因** | eltdx | 无 | 中（需先解决许可证） | ★★★ 板块雷达第 6 维「主线」的数据基础 |
| **财务三表** | eltdx / TickFlow | `data/financials/` 五表全空 | 中 | ★★ 基本面因子基础 |
| 逐笔成交 | eltdx | 无 | 高（量大） | ★★ 适合只做持仓股 |
| 集合竞价过程 | eltdx | 4 天快照 | 中 | ★★ |
| 五档盘口 | eltdx / tdxquant | `data/depth5/` 空 | 中 | ★★ 需先决定是否付费 |
| 北向持仓 | eltdx | 无 | 低 | ★ |
| 龙虎榜结构化 | fuyao→本地 | 仅 json 缓存 | 低 | ★ |

### 5.1 三个必须先想清楚的前置问题

**① eltdx 的许可证**：`Non-Commercial Research License`，禁止商业/付费/生产/转售。本地自用属研究范畴，但这是法律判断，不是技术判断。

**② tdxquant 的积分成本**：按积分计费，`billing_note` 明确「消耗与轮询频率、拉取范围直接相关」。按 60 秒轮询实时快照估算：**1440 轮/日 × 10 批 = 14400 次请求/日**。它的独有价值只有五档盘口。

**③ LGDB 的可用性**：2026-10-31 实测两次断连（11:02-11:06、20:5x），`ping 10.10.10.15` 100% 丢包，桥 3021 同样不通。恢复方式：Windows 侧 `schtasks /run /tn stockdb-service`。**任何依赖 LGDB 的实时链路都要有降级**。

---

## 六、怎么用：常见任务配数据源

### 6.1 「这个板块谁是龙头、谁在承接」

```
龙头 = 连板数优先，同板看成交额
     → /api/screener/limit-ladder（本地计算，无需外部源）

中军 = 流通市值大 + 成交额大 + 资金持续净流入
     → 市值：kline_daily_ext.float_mv（已有）
     → 资金流：main_net / amount（❌ 未落盘，需接 LGDB 资金流）
```

> **现状**：「中军」这个词在代码库里**零命中**，系统没这个概念，需要自己组合字段。

### 6.2 「这只票估值贵不贵」

```python
# 数据已在本地，直接用
import polars as pl
df = pl.read_parquet("data/kline_daily_ext/date=2026-10-30/part.parquet")
# pe_ttm / pb / total_mv / float_mv 都有
```

历史分位需要自己算：`pe_ttm` 在近 750 个交易日的分位。

> ⚠️ 市值/PE/PB **一律取 LGDB 原值**，不要用 TSP 的 `close` 自算 —— 跨除权日会偏小 2.37%。

### 6.3 「今天哪些板块是主线」

| 口径 | 数据源 | 说明 |
| :--- | :--- | :--- |
| 概念涨幅排名 | `ext_gn_ths` + `kline_daily` 本地聚合 | 需注意成分数差异（4~3889 只） |
| 涨停家数 | `/api/screener/limit-ladder` | 比涨幅更反映情绪 |
| **涨停原因** | eltdx（❌ 未接） | 最直观：「机器人概念 13 家涨停」 |

### 6.4 「ETF 现在什么价」

```
实时价 → gtimg（经 LGDB 桥 /realtime）  ← 唯一路径
日K    → data/kline_etf_daily（LGDB 回补）
净值   → data/fund_nav/part.parquet（eastmoney 上游）
除权   → data/adj_factor_etf/all.parquet（2026-10-31 新补，211 行）
```

### 6.5 取 cookie 调内部 API

```bash
COOKIE=$(python3 -c "import json,time; d=json.load(open('data/user_data/auth.json')); print('tf_session='+[k for k,v in d['sessions'].items() if v>time.time()][0])")
curl -H "Cookie: $COOKIE" http://127.0.0.1:8888/api/settings/data-sources
```

> ⚠️ **不带 cookie 会返回 HTML 前端页面**（不是 404），别误判成端点不存在。

---

## 七、已知的文档与代码不一致

记录我实际核对时发现的冲突，供后续修正。

| 声称 | 实际 | 位置 |
| :--- | :--- | :--- |
| 存在 `services/gtimg_realtime.py` | **文件不存在**，2026-10-26 已删除（重复劳动，少做 688 单位修正）。ETF 实时实际走 `quote_service._fetch_etf_realtime_via_bridge()` | `docs/data-structure.md` §一（**2026-11-02 已改正**） |
| 「ETF 已覆盖全市场 2085/2152 只」 | 分母 2152 是 2026-10-26 旧值（现维表 2267）；分子 2085 连显式口径都不是。且覆盖率有 A/B/C 三档口径不能混用 | `docs/data-structure.md` §一（**2026-11-02 已改为三档口径说明 + 指向探针**） |
| `AGENTS.md` 探活写 `curl :8888/api/health` | 该路径**没有对应路由**，落到 SPA 兜底 `main.py:766` 的 `/{full_path:path}` → 返 **200 + text/html**。`curl -f` 会把它当成功，**即使后端已挂**。真端点是 `GET /health`（200 + application/json + version）。讽刺的是 `main.py:579` 的 `AUTH_WHITELIST_EXACT` 里列了 `/api/health` | `AGENTS.md` L28（**待修**） |
| 「前端 N 个 API 调用，100% 有后端路由」 | 静态路径提取得 241 条唯一模板，**其中 1 条无后端路由**：`api.watchlistQuotes` → `/api/watchlist/quotes`（带 cookie 实测返 200 但 body 是 SPA 的 index.html）。该方法是**上游自带死代码**——无任何组件调用，v0.3.25 上游也有，非二开引入 | `frontend/src/lib/api.ts:3598` |
| 「`etf_symbol_count` 恒为 0」 | 已失效：`quote_service.py:964` 赋 `len(etf_records)`，生产路径 A 口径下非 0，且随桥抖动而变 | `docs/data-structure.md` §六（**2026-11-02 已改正**） |

> 判「某路径是不是真端点」的通用方法：`curl -o /dev/null -w '%{content_type}'`。返 `text/html` 就是 SPA 兜底，不是端点——**状态码 200 不能作为判据**。

---

## 八、更新本文件的时机

- [ ] 新增/移除数据源
- [ ] 某类数据的来源变更（如 ETF 日K 改走日常 provider）
- [ ] 新增本地数据目录
- [ ] 字段口径变更（单位、复权方式、涨跌幅表示法）
- [ ] 发现新的硬边界

**字段表部分**：改了数据源或表结构后，重跑生成脚本即可，不要手改。
