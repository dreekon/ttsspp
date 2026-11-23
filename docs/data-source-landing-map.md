# 数据源落盘地图（2026-11-05 实测）

> 目的：出问题时能**一眼定位**是哪个源、哪个时点、哪张表、哪一列、哪种写入语义出的错。
> 全部从代码与运行日志实测得出，不是照抄文档。官方基线仍是 `docs/data-structure.md`，本文只补"谁在什么时候写什么"。
>
> **2026-11-22 大规模停用**：LGDB 数据源及其采集/分析脚本（`akshare_collect`、`collect_nav_morning`、
> `collect_remote_aux`、`midday_scan`、`daily_board_*`、`s10_live_signal`、`preclose_decision` 等）多数已停用（文件仍保留），
> 表格中以 ~~删除线~~ 标注。两融 `collect_margin` 仍依赖 `lgdb_client.py`/`lgdb_writer.py`；`collect_nav_morning.py` 与
> `daily_board_review_v6.py` 文件仍在库且仍被现有调度引用，另行处理。**两融是唯一保留的 LGDB 数据依赖**（AxData 无两融表）。

## 一、源 → 表 → 列 → 时点 → 写入语义

| 源 | 入口 | 触发时点 | 写哪些表 | 列 | 写入语义 |
|---|---|---|---|---|---|
| **fuyao**（扶摇 SDK） | `plugins/fuyao` | 19:00 管道 + **20:00–07:00 每小时重试** | `kline_daily` / `kline_etf_daily` / `kline_index_daily` + 三张 enriched | symbol/date/OHLCV/amount（fuyao 本身不写 `source` 值；ETF 的 `source` 由 gtimg 聚合/回补路径写入） | **merge-upsert**（只增不删） |
| **fuyao**（同一 key） | `services/index_sync.py` | 同上 | `instruments` / `instruments_etf` / `adj_factor` / `adj_factor_etf` | 见 `data-structure.md` §二 | merge |
| **fuyao** | ext 配置（`schedule_minutes=1440`） | 18:40 左右 | `ext_gn_ths`（概念）/ `ext_hy_ths`（行业） | symbol/code/股票代码/简称/所属概念或行业 | **snapshot 覆盖** |
| **gtimg**（腾讯 `qt.gtimg.cn` / `ifzq.gtimg.cn`） | `services/intraday_persist.py`、`quote_service.py` | 盘中每 5 分钟（09:30–15:33）；收盘 15:31–15:33 落最终版 | `kline_minute` / `kline_etf_minute`（分钟）→ 聚合出 `kline_etf_daily`（带 `source=gtimg_agg`）；`quote_service` 还会 **覆写** `kline_daily` / `kline_etf_daily` 当日分区 | 分钟 6 列；聚合日K 9 列（含 `source`） | 分钟=merge；**日K 有覆写路径** |
| ~~**LGDB**（`10.10.10.10:7899` 经桥 `:3021`）~~ **已于 2026-11-22 下线** | ~~`data/data_sources/lgdb.yaml` + `services/lgdb_*`~~ | — | 原写 `kline_*_ext`、分钟K 回补、板块/概念/情绪/龙虎榜/两融；现由 AxData + 本地 ext 表接管（两融除外） | — | — |
| **eltdx**（`127.0.0.1:8775`） | ext 配置 | 18:40 / 18:42 | `ext_limit_board`（涨停+炸板明细）/ `ext_market_mood`（市场情绪） | **15 列**：symbol/date/name/limit_type/limit_reason/limit_reason_extra/industry/seal_amount/limit_time/broken_count/board_level/highest_board_level/consecutive_limit_days/success_rate/code。**2529 个日期分区，2016-06-01 起**；11-05 = 涨停 84 + 炸板 49 | merge（去重键因表而异） |
| **Miniflux RSS** | `news_collect_seg.py` → `import_news_to_ext.py` | 采集 08:25 / 14:00 / 18:30 / 22:21；落库 **22:24**；聚合 **22:30** | `news_feed`（22:24）、`news_count`（22:30） | date/published_at/category/feed_title/title/url… | append |
| **同花顺导出** | `import_trades.py`（手动） | 手动 | `user_trades` | date/trade_date/code/name/action/qty/price/amount/fee/cash_balance/position_balance/market/source/updated_at/seq | **merge 去重**（`concat` 旧表+新行后整表重写） |
| ~~**akshare**~~ **2026-11-22 下线** | ~~`akshare_collect.py`~~ | — | 原写 LGDB 情绪/龙虎榜；现由 AxData `market_mood` / `dragon_tiger_*` 接管 | — | — |
| ~~**净值采集**~~ **2026-11-22 下线** | ~~`collect_nav_morning.py`~~ | — | 原双写 LGDB `etf_nav` + 本地 `fund_nav`；现由 AxData `fund_nav` 单一主源接管（见下一行） | — | — |
| **净值（新主源）** | AxData `fund_nav_sync.py` | 20:30（交易日） | AxData `data/core/fund_nav.parquet`，TSP 经 HTTP 读取 | code/date/nav/acc_nav/source | AxData 侧主键 upsert；TSP 每只取最新一条。日更默认 S10 池 10 只，`--all-funds` 可一次性回补全市场 2,298 只（约 334 万行 / 25–30 MB） |
| **个股资金流** | AxData `moneyflow_sync.py` | 20:30（交易日） | AxData `data/core/moneyflow.parquet`，TSP 经 HTTP 读取 | instrument_id/symbol/trade_date/main_net… | AxData 侧主键 upsert；TSP 按日期取尾部 N 行 |

> **2026-11-10 更新（盘中分钟）**：`intraday_persist` 取数源默认改为 AxData `minute_live`
> （`source=axdata`，21 次本地请求 ≈38s/轮），AxData 未覆盖的标的回落 gtimg；
> 落盘表仍是 `kline_minute_live` / `kline_etf_minute_live`。偏好键
> `intraday_minute_source` 可切回 `gtimg`，详见
> [`intraday-minute-source-axdata-2026-11-10.md`](intraday-minute-source-axdata-2026-11-10.md)。

> **2026-11-10 更新（日K扩展字段）**：`kline_daily_ext` / `kline_etf_daily_ext`
> 的写入方默认改为 **AxData `daily` 宽表**（`services/axdata_daily_ext.py`），
> 一次按日窗口取全，不再逐标的打 LGDB `日k:{code}:{ymd}`。表结构、分区名、
> owner（`lgdb_ext_backfill`）与读取端全部不变；2026-11-13 起 LGDB 回补分支
> 已下线，`daily_ext_source` 仅接受 `axdata`。2026-11-09 实测股票
> 5,522/5,522、ETF 2,066/2,066 键完全重合，13 个数值字段 0 差异。

> **2026-11-10 更新（净值 / 资金流消费端）**：S10 溢价页净值默认改读 AxData
> `fund_nav`（`services/axdata_fund_nav.py`），个股资金流面板默认改读 AxData
> `moneyflow`（`services/axdata_moneyflow.py`）。**2026-11-13 起 LGDB 回退分支
> 全部下线**：净值只剩 `axdata → local` 两级，资金流只剩 `axdata` 一级；
> `fund_nav_source` 仅接受 `axdata`/`local`，`moneyflow_source` 仅接受 `axdata`。
> 注意 AxData `acc_nav` 是累计净值（元），与本地表「累计涨幅%」同名不同义，
> 读取侧显式置空。

## 二、一天的时间轴（谁先写谁后写）

```
08:25  新闻采集 ──► news seg JSON
08:30  新闻素材 → 08:35 LLM 早报
20:30  AxData 净值同步 ──► fund_nav（code/date/nav/acc_nav/source）
09:30  竞价报告
09:30~ 每 5 分钟：gtimg 分钟K ──► kline_minute / kline_etf_minute
       └─ 同时聚合写当日 ETF 日K（source=gtimg_agg）+ quote_service 覆写当日日K
15:31~15:33  buffer 最终版落盘（ETF 日K 聚合 rows≈2175）
18:10  两融（读 LGDB —— 唯一保留的 LGDB 依赖，端点当前不可达）
18:30  新闻采集 → 18:40 素材 → 18:45 LLM
18:40  ext 快照拉取（fuyao 概念/行业 + eltdx 涨停/情绪）
19:00  **daily_pipeline 主跑**：fuyao 全量回补（365 天窗口）→ 覆盖为官方口径
20:00~07:00  **每小时重试**（core_ready 未就绪就整条管道重跑，最多 12 次）
22:21  新闻采集 → 22:24 落 news_feed → 22:30 聚合 news_count
```

## 三、冲突点（同一张表被多个源写）—— 问题都出在这里

| 表 | 谁写 | 语义冲突 |
|---|---|---|
| `kline_etf_daily` | gtimg（buffer 聚合，带 `source`）↔ fuyao（官方，无 `source`） | 11-04 分区确实是 2109 行/无 `source`（丢 87 只），但**归因已修正**：不是"fuyao 抹掉 gtimg"，现行代码里 append 是 merge、拿不掉品种也拿不掉列。见 §7.2 |
| `kline_daily` | gtimg（`quote_service.flush_live_daily` **覆写**）↔ fuyao（merge） | 盘中覆写后靠 19:00 merge 修正；若 19:00 源不全，盘中残缺版会被当成收盘 |
| `kline_index_daily` | fuyao（官方） | **无 `source` 列**，查来源那条判据不适用；曾观测到 11-05 只剩 8 行，后续恢复至 568 行，见 §7.4 |
| `kline_minute` / `kline_etf_minute` | gtimg（盘中）↔ AxData（回补） | 同一分钟可能被两源各写一次，靠 merge keep=last 决胜负（后写者赢）。2026-11-22 起回补方不再是 LGDB |
| `kline_daily_enriched` / `kline_etf_enriched` | 盘中增量计算 ↔ 19:00 全量重算 | 盘中版指标基于不完整当日数据 |
| `ext_gn_ths` / `ext_hy_ths` | fuyao snapshot | 整表覆盖，源挂一天就退回旧快照且无告警 |
| `fund_nav` | AxData `fund_nav` ↔ 本地表 | 跨境 T+1，全表 max 会掩盖（必须按 code 分组看） |

**三种写入语义的风险等级**：

1. **merge-upsert**（`append_*`）：只增不改，最安全。11-03 就是这种 → 官方 1717 + 兜底 459 = 2176 共存。
2. **覆写**（`flush_live_daily*`、snapshot 类 ext）：整个分区被替换，少一只就真少一只。
3. **删除重建**（`repair_integrity_issues` 的清理、`data_integrity` 的 `rmtree`）：最危险，删完靠单源重建，源不全就是永久缺口。

## 四、11-04 事故：时间线与修正后的结论

```
15:33  gtimg 聚合当日 ETF 日K → 2175 只（含 87 只 LOF），source=gtimg_agg
19:00  日K管道跑完，core_ready 判「就绪」（只看股票 enriched 行数）
19:03  ETF 官方源未返回数据 → 回退，19:03–19:10 sync_and_persist_etf_daily（merge）
01:00  重试 job 触发（判的是 cn_today()=11-05，新的一天、无收盘数据）
01:38  ETF 重写跑完（仍走 merge）
01:45  11-04 分区 mtime 落在这里 → 2109 只、source 列消失
       └─ 缺的 87 只 = 18xxxx(23) + 50xxxx(59) + 16xxxx(5)，全是低流动性 LOF/REIT
```

**修正后的结论（原结论有误，见 §7.2）**：

- 时间线中的时刻与数字都被日志证实，**但"重试循环导致分区被重写"这一步归因不成立**：
  01:38–01:45 那条路径是 `append_etf_daily`（merge-upsert），merge 不会移除已有品种、
  也不会删掉 `source` 列。能产生「品种消失 + 列消失」的只有整分区覆写。
- 凌晨那 8 次重试在 `pipeline_state` 里全是 `coverage=0.0 / rows=0` —— 它们**空转了**，
  根本没走到取值阶段。真正的缺陷是「判据看的是"今天"而非"该补的那天"」，已修。
- 因此：**11-04 那份残帧不是现行代码产出的**（疑似当时磁盘上的旧版本代码），
  但它暴露的真实问题 —— **覆写路径无容量守卫** —— 已补上（见 §7.5）。

## 五、据此该加的判据（按性价比排序）

| 判据 | 判什么 | 能抓 |
|---|---|---|
| **品种覆盖** | 每日 symbol 数 ≥ 近 20 日中位数 × 95%，且 `source` 列存在 | 11-04（2109 vs 2176）、10-26/27/28/29 |
| ✅ **品种差集（已落地）** | 相邻交易日 symbol 差集，丢 > 3 只即 REGRESSION | 实证发现 ETF **每天都在丢** 11–25 只（§7.3）；index 曾出现 11-05 只剩 8 行（§7.4） |
| ✅ **覆写前容量守卫（已落地）** | 整分区替换前比对现存分区行数/品种 | 直接拦住"少一只就真少一只"那一类 |
| **双源共存** | `kline_etf_daily` 当日分区应同时有官方与 `gtimg_agg` 两种 source（除全官方日） | 兜底被覆盖 |
| **回补后复查** | 19:00 与 02:00 各查一次（现在只有 16:30，那时官方还没跑） | 官方回补失败/残缺 |
| ⚠️ **写语义白名单（未做）** | 日K 只允许 merge 写；出现覆写即 FAIL | 01:40 那种重写。**注意**：`flush_live_daily_asset` 是现役覆写路径，直接禁掉会打断盘中日K落盘，需先确认调用方语义再动 |
| **ext 新鲜度** | `ext_gn_ths`/`ext_hy_ths` 的 `last_run` 超过 36h 告警 | 快照源静默停更 |

## 六、怎么用这张图排障（三步）

1. **看列**：分区有没有 `source` 列？有 → 兜底源参与过；没有 → 只有官方源写过。
2. **看行数**：和相邻交易日比，少 5% 以上 → 某个源覆盖不全（查该源当日拉取失败日志）。
3. **看 mtime**：分区在 19:00 之后、特别是 **20:00–07:00 之间**被改过 → 是重试循环干的，不是人工。

---

## 七、核实记录（2026-11-05，逐条对代码与数据实证）

上一版有几处归因不成立，这里按实证改写，避免下次照着错的结论修错地方。

### 7.1 哪些说法被证实

| 说法 | 证据 |
|---|---|
| 写入语义分三档、风险差三个量级 | 代码：`append_*_daily` → `_optimistic_upsert_partition` 是 merge（`unique(subset=["symbol","date"], keep="last")`）；`flush_live_daily_asset` → `_atomic_write_parquet` 是整分区覆写 |
| `core_ready` 判据不含 ETF 品种覆盖 | `pipeline_state.py` 的 `compute_readiness()`：只看 `universe_size` 与 `kline_daily_enriched` 行数之比，`ENRICHED_COVERAGE_MIN=0.90` |
| ~~`collect_nav_morning` 是双写~~ **2026-11-22 该脚本已停用（文件仍在库）** | 历史事实：曾先 `write_rows(client, spec_for("etf_nav"), rows)` 写 LGDB，再 `_write_local_nav(rows)` 写本地。现由 AxData `fund_nav` 单一主源接管，双写问题不复存在 |
| `import_trades` 是 merge 去重 | `write_local()`：`pl.concat([old,new]).unique(subset=["date","seq"], keep="last")` → **原文档写"整表覆盖"是错的** |

### 7.2 哪些说法不成立

| 原说法 | 实证结果 |
|---|---|
| 11-04 分区丢品种是"重试循环重拉 365 天窗口、官方源覆盖兜底" | **不成立**。`data/pipeline_state/*.json` 显示 11-04 那 8 次凌晨重试全部 `coverage=0.0 / rows=0`，是**空转门禁**，没到取值阶段；而真正的 ETF 重写发生在 01:38–01:45，走的是 `append_etf_daily`（merge），merge 拿不掉已有品种，也拿不掉 `source` 列。**当前代码里没有能产生"2176→2109 且 source 列消失"的路径** —— 那份残帧不是现行代码的自然产物（疑似磁盘上当时的旧版本代码）。 |
| 11-04 事故"用这张图一查就出来"，根因是重试循环 | 重试循环**确实有缺陷**，但缺陷是**另一个**：`_pipeline_retry()` 判的是 `cn_today()`，而它从 20:00 跑到次日 07:00，00:00 之后"今天"已是新的一天、尚无收盘数据，于是**每轮必然判未就绪、空转 8 轮**（日志逐条吻合：02:00–07:00 每轮都打"核心数据未就绪"，且每轮跑到接近整点才结束）。 |

### 7.3 新发现：ETF 品种不是偶发丢失，是**每个交易日都在丢**

用 `scripts/ops/repair_daily_partitions.py --audit` 扫最近 25 个交易日：

```
kline_etf_daily 每日 lost: 19 22 11 24 15 15 96 25 16 22 13 17 16 87 15 …
```

- 日常日就丢 11–25 只，**25 个交易日累计有 224 只不同品种被丢过至少一次**。
- 丢失集中在 `50x`(SH REIT)、`16x/18x`(SZ LOF/老封基) —— 全是低流动性品种。
- 它们**全部存在于 `instruments_etf` 维表**，也都能被 `symbol_codec.symbol_from_bare` 正确解析 → **不是后缀规则问题**。
- 直接机理：这些品种在 gtimg 分钟拉取里**时有时无**（`gtimg ETF 分钟拉取: ok=2xxx failed=7x~17x`，平均 101 只/轮失败，且失败原因从未落日志），日K 由分钟聚合而来，分钟没有它就当天没有它。

### 7.4 `kline_index_daily` 同样在丢，而且更严重

```
11-03 599 行 → 11-04 568 行(丢 31) → 11-05 曾只剩 8 行(丢 560)，后续恢复到 568 行
```

指数表**没有 `source` 列**，原文档"看 source 列判断来源"这条对它不适用。

### 7.5 已落地的三条防线

| 防线 | 位置 | 作用 |
|---|---|---|
| 分区审计 | `app/services/daily_partition_audit.py` + `scripts/ops/repair_daily_partitions.py --audit` | 逐日比对品种差集，输出 REGRESSION；可离线跑、可进 CI |
| 覆写守卫 | `KlineRepository.flush_live_daily_asset()` | 整分区替换前比对现存分区，少超过 3 只就**拒绝写入**并 `logger.error`，保住更全的那份 |
| 就绪判据扩容 | `pipeline_state.missing_summary()` + `etf_coverage()` | 08:00 告警里增加「ETF 日K 较前一交易日少 N 只」，不再只看股票 enriched |
| 重试判据修正 | `daily_pipeline._pipeline_retry()` | 今天没就绪且上一交易日也没就绪时，补跑的是**上一交易日**，不再凌晨空转 |

### 7.6 修复工具（有损补齐，慎用）

```
python scripts/ops/repair_daily_partitions.py --repair 2026-11-04 \
    --table kline_etf_daily --dry-run      # 先看，再决定
```

语义边界：补回的品种 OHLCV 取自「此前最近一个存在该品种的分区」，打标 `repair_source`，
是**估值口径近似、非当日成交事实**。若当日后续有真实数据，merge 会以 `keep="last"` 覆盖，不会挡住修正。

**排障第 0 步（先跑这个，比肉眼看三处更准）**：

```
python scripts/ops/repair_daily_partitions.py --audit --last 15
```

它会逐日打出 `rows/prev/lost/gained/source` 与 REGRESSION，并直接给出行数差来源。
上面三步仍适用于需要判断"某一天为什么少"的场景。
