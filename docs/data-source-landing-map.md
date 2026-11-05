# 数据源落盘地图（2026-11-05 实测）

> 目的：出问题时能**一眼定位**是哪个源、哪个时点、哪张表、哪一列、哪种写入语义出的错。
> 全部从代码与运行日志实测得出，不是照抄文档。官方基线仍是 `docs/data-structure.md`，本文只补"谁在什么时候写什么"。

## 一、源 → 表 → 列 → 时点 → 写入语义

| 源 | 入口 | 触发时点 | 写哪些表 | 列 | 写入语义 |
|---|---|---|---|---|---|
| **fuyao**（扶摇 SDK） | `plugins/fuyao` | 19:00 管道 + **20:00–07:00 每小时重试** | `kline_daily` / `kline_etf_daily` / `kline_index_daily` + 三张 enriched | symbol/date/OHLCV/amount（ETF 无 `source` 列） | **merge-upsert**（只增不删） |
| **fuyao**（同一 key） | `services/index_sync.py` | 同上 | `instruments` / `instruments_etf` / `adj_factor` / `adj_factor_etf` | 见 `data-structure.md` §二 | merge |
| **fuyao** | ext 配置（`schedule_minutes=1440`） | 18:40 左右 | `ext_gn_ths`（概念）/ `ext_hy_ths`（行业） | symbol/code/股票代码/简称/所属概念或行业 | **snapshot 覆盖** |
| **gtimg**（腾讯 `qt.gtimg.cn` / `ifzq.gtimg.cn`） | `services/intraday_persist.py`、`quote_service.py` | 盘中每 5 分钟（09:30–15:33）；收盘 15:31–15:33 落最终版 | `kline_minute` / `kline_etf_minute`（分钟）→ 聚合出 `kline_etf_daily`（带 `source=gtimg_agg`）；`quote_service` 还会 **覆写** `kline_daily` / `kline_etf_daily` 当日分区 | 分钟 6 列；聚合日K 9 列（含 `source`） | 分钟=merge；**日K 有覆写路径** |
| **LGDB**（`10.10.10.10:7899` 经桥 `:3021`） | `data/data_sources/lgdb.yaml` + `services/lgdb_*` | 01:46 起每小时 ext 回补；分钟K 回补按需 | `kline_*_ext`（复权扩展）、`kline_minute`/`kline_etf_minute`（历史回补）、板块/概念/情绪/龙虎榜/两融（读，不落本地） | 8 列 + `transforms: volume: value/100`（股→手） | merge |
| **eltdx**（`127.0.0.1:8775`） | ext 配置 | 18:40 / 18:42 | `ext_limit_board`（涨停明细）/ `ext_market_mood`（市场情绪） | symbol/date/name/limit_type…；情绪表无 symbol（首列 date） | merge（去重键因表而异） |
| **Miniflux RSS** | `news_collect_seg.py` → `import_news_to_ext.py` | 采集 08:25 / 14:00 / 18:30 / 22:21；落库 **22:24**；聚合 **22:30** | `news_feed`（22:24）、`news_count`（22:30） | date/published_at/category/feed_title/title/url… | append |
| **同花顺导出** | `import_trades.py`（手动） | 手动 | `user_trades` | date/trade_date/code/name/action/qty/price/amount/fee/cash_balance/position_balance/market/source/updated_at/seq | **merge 去重**（`concat` 旧表+新行后整表重写） |
| **akshare** | `akshare_collect.py` | 15:35 / 22:06 | 写 **LGDB**（情绪/龙虎榜），不落本地 parquet | — | 远程写 |
| **净值采集** | `collect_nav_morning.py` | 09:13 | **双写**：LGDB `etf_nav` 表 + 本地 `data/fund_nav/part.parquet` | code/date/nav/acc_nav/source/created_at | 本地按 code+date 去重保最新 |

## 二、一天的时间轴（谁先写谁后写）

```
08:25  新闻采集 ──► news seg JSON
08:30  新闻素材 → 08:35 LLM 早报
09:13  净值采集 ──► fund_nav（code/date/nav/acc_nav/source）
09:30  竞价报告
09:30~ 每 5 分钟：gtimg 分钟K ──► kline_minute / kline_etf_minute
       └─ 同时聚合写当日 ETF 日K（source=gtimg_agg）+ quote_service 覆写当日日K
15:31~15:33  buffer 最终版落盘（ETF 日K 聚合 rows≈2175）
15:35  akshare（写 LGDB）+ remote_aux
18:10  两融（读 LGDB）
18:30  新闻采集 → 18:40 素材 → 18:45 LLM
18:40  ext 快照拉取（fuyao 概念/行业 + eltdx 涨停/情绪）
19:00  **daily_pipeline 主跑**：fuyao 全量回补（365 天窗口）→ 覆盖为官方口径
20:00~07:00  **每小时重试**（core_ready 未就绪就整条管道重跑，最多 12 次）
22:06  akshare 晚盘补采
22:21  新闻采集 → 22:24 落 news_feed → 22:30 聚合 news_count
01:46  起每小时 LGDB ext 回补（当日未入库就跳过）
```

## 三、冲突点（同一张表被多个源写）—— 问题都出在这里

| 表 | 谁写 | 语义冲突 |
|---|---|---|
| `kline_etf_daily` | gtimg（buffer 聚合，带 `source`）↔ fuyao（官方，无 `source`） | **已实发事故**：11-04 官方回补把 buffer 的 87 只 LOF 抹掉，且丢了 `source` 列 |
| `kline_daily` | gtimg（`quote_service.flush_live_daily` **覆写**）↔ fuyao（merge） | 盘中覆写后靠 19:00 merge 修正；若 19:00 源不全，盘中残缺版会被当成收盘 |
| `kline_minute` / `kline_etf_minute` | gtimg（盘中）↔ LGDB（回补） | 同一分钟可能被两源各写一次，靠 merge keep=last 决胜负（后写者赢） |
| `kline_daily_enriched` / `kline_etf_enriched` | 盘中增量计算 ↔ 19:00 全量重算 | 盘中版指标基于不完整当日数据 |
| `ext_gn_ths` / `ext_hy_ths` | fuyao snapshot | 整表覆盖，源挂一天就退回旧快照且无告警 |
| `fund_nav` | 09:13 采集 ↔ LGDB 净值 | 跨境 T+1，全表 max 会掩盖（必须按 code 分组看） |

**三种写入语义的风险等级**：

1. **merge-upsert**（`append_*`）：只增不改，最安全。11-03 就是这种 → 官方 1717 + 兜底 459 = 2176 共存。
2. **覆写**（`flush_live_daily*`、snapshot 类 ext）：整个分区被替换，少一只就真少一只。
3. **删除重建**（`repair_integrity_issues` 的清理、`data_integrity` 的 `rmtree`）：最危险，删完靠单源重建，源不全就是永久缺口。

## 四、11-04 事故用这张图定位

```
15:33  gtimg buffer 聚合 → 2175 只（含 87 只 LOF），source=gtimg_agg
19:09  fuyao 官方 merge  → 应共存（像 11-03）
01:40  20:00–07:00 的重试循环又跑了一遍整条管道（core_ready 未满足）
01:45  kline_etf_daily/date=2026-11-04 被重写 → 2109 只、source 列消失
       └─ 缺的 87 只 = 18xxxx(23) + 50xxxx(59) + 16xxxx(5)，全是 fuyao 拿不到的 LOF
11-05  这 84 只在当日全靠 gtimg_agg 才存在
```

**结论**：不是采集失败，是"官方源覆盖兜底源，而官方源对 LOF 覆盖不全"。触发条件是**夜间重试循环**——它把 365 天窗口重拉一遍，而重试的判据（`core_ready`）只看核心数据，不看"品种覆盖数"。

## 五、据此该加的判据（按性价比排序）

| 判据 | 判什么 | 能抓 |
|---|---|---|
| **品种覆盖** | 每日 symbol 数 ≥ 近 20 日中位数 × 95%，且 `source` 列存在 | 11-04（2109 vs 2176）、10-26/27/28/29 |
| **双源共存** | `kline_etf_daily` 当日分区应同时有官方与 `gtimg_agg` 两种 source（除全官方日） | 兜底被覆盖 |
| **回补后复查** | 19:00 与 02:00 各查一次（现在只有 16:30，那时官方还没跑） | 官方回补失败/残缺 |
| **写语义白名单** | 日K 只允许 merge 写；出现覆写即 FAIL | 01:40 那种重写 |
| **ext 新鲜度** | `ext_gn_ths`/`ext_hy_ths` 的 `last_run` 超过 36h 告警 | 快照源静默停更 |

## 六、怎么用这张图排障（三步）

1. **看列**：分区有没有 `source` 列？有 → 兜底源参与过；没有 → 只有官方源写过。
2. **看行数**：和相邻交易日比，少 5% 以上 → 某个源覆盖不全（查该源当日拉取失败日志）。
3. **看 mtime**：分区在 19:00 之后、特别是 **20:00–07:00 之间**被改过 → 是重试循环干的，不是人工。
