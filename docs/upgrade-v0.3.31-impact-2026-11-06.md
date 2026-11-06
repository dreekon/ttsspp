# v0.3.31 升级影响评估（2026-11-06）

> 结论：v0.3.31 是「个股图表 + ETF 分时链路 + 自选补齐 + 扩展展示」版本，
> **不解决**当前 T1~T16 中的任何数据完整性/覆盖类根因。升级后仍需按
> [`todo-priority-2026-11-06.md`](todo-priority-2026-11-06.md) §4 推进。

## 1. 官方改动落点

| 官方改动 | 主要文件 | 对我们的意义 |
| :--- | :--- | :--- |
| 个股详情换 Lightweight Charts | `frontend/src/components/charts/*`、`StockPanel.tsx`、`StockDailyKChart.tsx`、`StockIntradayChart.tsx` | 纯展示升级；本地 `MoneyflowPanel` 等二开内容仍挂在详情弹窗内 |
| ETF 分时日期/数据源路由 | `backend/app/api/kline.py`、`services/kline_sync.py`、`services/minute_shared_pull.py` | 与我们已有的 ETF 分钟分表重复；已改为官方实现，删除本地重复迁移/清理 |
| ETF 价格三位小数 | `frontend/src/lib/pricePrecision.ts`、列表/详情/提醒 | 修复 ETF 展示精度；与 TODO 无直接对应 |
| 自选按需补齐 | `backend/app/services/daily_bootstrap.py`、`api/watchlist.py`、`useWatchlistPrepare.ts` | 解决「自选/详情缺日K时无数据」的体验问题；不做历史分区回补 |
| 扩展数据按日/按日内 | `backend/app/api/ext_data.py`、`ExtSparkChart.tsx` | 改进 ext 迷你图；不解决 ext 源缺口 |
| 开放个股详情调用 | `frontend/src/extensions/stockPreview.ts`、`docs/page-sdk.md` | 新增二开能力；与 TODO 无直接对应 |
| 数据版本 SSE | `quote_service.py`、`intraday.py`、`useDataVersions.ts` | 补齐后通知前端刷新；不改变 `quote_ts` 合并语义 |

## 2. 对 T1~T16 的覆盖

| ID | 待办 | v0.3.31 是否解决 | 依据 |
| --- | --- | --- | --- |
| T1 | `full_minute=lgdb` 盘中空转 | 否 | 未改 `minute_refresh.py` 的 `full_minute` 路由/时段 |
| T2 | 历史 ETF 少品种缺口 | 否 | `daily_bootstrap` 只做单标的按需日K，不回补历史分区 |
| T3 | N0-5 ext 源缺口 | 否 | 未新增 ext 数据源；仅改展示粒度 |
| T4 | `etf-lof-sparse` 白名单偏宽 | 否 | 未改 `known-gaps.yaml` 匹配语义 |
| T5 | `quote_ts` merge-upsert 保留旧值 | 否 | `repository.py` 官方新增的是 `prepared_daily`，未改 `_optimistic_upsert_partition` |
| T6 | ETF `adj_factor` 日志噪声 | 否 | 未改 `index_sync.sync_etf_adj_factor` |
| T7 | `ext_market_mood` 每轮 WARNING | 否 | 未改因子注入的 snapshot 表识别 |
| T8 | `trading_calendar.load()` 缓存不区分 `data_dir` | 否 | 未改 `trading_calendar.py` |
| T9 | AxData sidecar | 否 | 未涉及 |
| T10 | M11 同日 summary 不一致告警 | 否 | 未改 eltdx raw 对账 |
| T11 | `920085.BJ` 不在维表 | 否 | 未改维表同步口径 |
| T12~T16 | P3 调度/运维/旧清单 | 否 | 未涉及 |

## 3. 间接改善（不等于解决根因）

- **ETF 分时/详情**：官方的分时日期与数据源路由修正，减少 ETF 当日分时的
  「查不到/查错日」问题；但 T1 的 `full_minute=lgdb` 仍会在盘中返回空。
- **自选/详情缺日K**：`daily_bootstrap.ensure_history` 在本地无数据时按当前
  日K路由补单标的，并写入 `prepared_daily` 展示回退；不补历史分区，不改
  `known-gaps`。
- **ETF 提醒/列表精度**：三位小数修正避免 ETF 价格被四舍五入到两位；
  与已有的涨跌停/点位提醒口径需要一起复核。
- **数据新鲜度**：`data_updated` SSE + `prepared_daily` 让补齐后的列表/详情
  能刷新；不改变 T5 的 `quote_ts` 合并语义。

## 4. 本次保留的本地增量

`backend/app/services/kline_sync.py` 相对 v0.3.31 只保留 3 处上游没有的能力：

1. `_realtime_snapshot_records()`：日K实时快照走当前偏好数据源，不再绕过
   provider 直连 TickFlow（2026-11-03 教训）。
2. `_MINUTE_CANONICAL_COLUMNS` / `_align_minute_columns()` /
   `_read_minute_partition_wide()`：分钟分区列宽/列序归一，防止 polars
   位置对齐导致收盘落盘失败或历史行丢失。
3. `_fetch_minute_single()` 的 gtimg 实时前置源：详情分时当日/昨日优先
   走 gtimg，失败再回落到 custom/TickFlow。

ETF 分钟分表、`symbol=`→`date=` 迁移、null-datetime 清理已改由官方
v0.3.31 实现；本地重复实现与本机已无历史 `symbol=` 分区的 ETF 迁移测试已删除。

## 5. 验证

- 后端全量：`4758 passed, 8 skipped, 1 xfailed`（258s）。
- 前端：`tsc --noEmit` 通过；`vitest run` 93 个测试文件 / 643 条通过；
  `vite build` 通过。
- 冲突：`backend/app/services/kline_sync.py`、`backend/tests/test_minute_routing.py`
  两处文本冲突已解决；其余 111 个上游文件自动合并。

## 6. 提交状态

- 已提交 `e0d59133`（升级与冲突收敛）和 `649ae519`（baseline 记录），
  工作区干净。
- `docs/upgrade-manifest.yaml` 的 baseline 已更新为 `e0d59133` / `v0.3.31`。
- `scripts/ops/upgrade_surface.py` 当前 `failures=0`；26 条 WARN 中 25 条是
  baseline 已吸收条目，1 条是 `HEAD(649ae519) != baseline(e0d59133)`，
  属 manifest 自身提交位于代码基线之后的预期提示。
- **遗留升级流程债**：官方 tag `v0.3.31` 尚未进入 `main` 祖先链，
  `git describe` 仍显示 `v0.3.30-102-g649ae519`；处理方案见
  [`handoff-2026-11-06-v0.3.31.md`](handoff-2026-11-06-v0.3.31.md) §3 B0。
