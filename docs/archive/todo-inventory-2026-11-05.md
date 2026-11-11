# TSP 全项目待办清单（2026-11-05 汇总）

> 本清单把散落在 `docs/` 各文档、`.workbuddy/memory/`、代码注释、以及 2026-11-05 本会话核实中新发现的问题合并成一份，
> 逐条标注**来源**与**当前核实状态**（已解决 / 部分完成 / 仍待办 / 需用户拍板）。
> 核实方式：读文档原文 + 读代码 + 查磁盘现状（2026-11-05）。
> 维护约定：勾掉一条请在「状态」列改词并注明核实日期，不要删行（保留来源可追溯）。
>
> **2026-11-05 晚补充**：数据架构专项审核的完整实测证据见
> [`docs/data-architecture-audit-2026-11-05.md`](data-architecture-audit-2026-11-05.md)
> （含复现命令）。本节新增 D7/D8/D9 与 M7~M12，并修正 D1/D5 的表述。
>
> **2026-11-06 交接复核**：已完成 schema registry、写前归一、schema audit、data health
> 和部分写入守卫；当前数据仍为 `red`，历史 Parquet 未迁移，运行中的服务也未加载本轮
> 新代码。完整证据、失效旧结论和下一会话顺序见
> [`docs/data-contract-health-handoff-2026-11-06.md`](data-contract-health-handoff-2026-11-06.md)。
>
> **2026-11-06 优先级重排**：核验后的执行顺序与本轮新增证据见
> [`docs/todo-priority-2026-11-06.md`](todo-priority-2026-11-06.md)。

---

## 一、P0 —— 数据正确性（有真实数据缺口或在持续损坏）

| # | 待办 | 来源 | 状态 | 说明 / 验收 |
|---|------|------|------|------------|
| D1 | ETF 日K **每个交易日**丢品种 **70~87 只**（占分母 2269 的 3.8%），最近 25 个交易日并集仅 2202 只 → **67 只从未出现过**（`158xxx` LOF、`50x` 沪 REIT、`562/561` 新 ETF） | 本会话核实（2026-11-05） | 部分完成 | 根因已定位到写入口径（R13）：回补脚本删除域取「ext∩维表」、合并裁列。已修：删除域改为**维表**、保留全部列、残缺分区拒建、11-04 现场补齐 80 只；失败标的清单已落日志（M6）。**剩余缺口：gtimg 分钟失败仍无自动重试**。验收：`repair_daily_partitions.py --audit` 最近 5 日 0 REGRESSION，且收盘后「维表 − 当日落盘」差集只剩停牌/退市/占位白名单 |
| D2 | `kline_index_daily` 品种丢失：11-03 599 → 11-04 568（lost 31）→ 11-05 568，**丢失后未被补回** | 本会话核实 | 部分完成 | 同 D1 机理；该表**无 source 列**，现有「看 source 列」判据对它无效。验收：同上 |
| D3 | `kline_index_enriched` 自 2026-10-12 起**永久缺 3 列**（`turnover_rate`/`consecutive_limit_ups`/`consecutive_limit_downs`），10-09 有 15 列、10-12 起只有 12 列 | 本会话全分区 schema 普查 | **已关闭旧结论（2026-11-06）** | 当前 `schema_registry.py` 将指数 enriched 定义为 12 列窄表；最近分区符合契约，不应把股票专用列强行加回。历史 1990 个更老分区仍有 `quote_ts` 缺口，归入 D6，不按“恢复 15 列”处理 |
| D4 | `kline_daily_ext` 5 个 16 列分区（10-26~10-30）计划裁回 13 列，未执行 | `docs/data-structure.md:621` | **已关闭旧结论（2026-11-06）** | 当前 registry 定义 `kline_daily_ext` / `kline_etf_daily_ext` 为 16 列，含 `turnover`/`volume_hand`/`source`；这 5 个分区已经符合契约。不要再裁回 13 列，历史 13 列分区留给 D6 统一处理 |
| D5 | ~~涨停判定退化为理论价口径（准确性风险）~~ → **降级为「维表缺权威价」完整性项** | `.workbuddy/memory/MEMORY.md:74` | **已澄清（2026-11-05 实测）** | **准确性不成立**：用 eltdx `helpers.daily_price_limits` 对打 526 只（194 ST + 308 北交所 + 6 只跌停股），理论价与权威价 **0 差异**；ST 10% 规则正确（`price_limits.MAIN_BOARD_ST_LIMIT_CHANGE_DATE=2026-07-06`，eltdx 返回 `st_main_10pct`，`603595` 本地 26.48×1.1=29.13 = 权威 29.13）。**剩余真问题**：`instruments.limit_up/limit_down` 5890 行全 null（能力缺失，非错值）。新验收：维表补权威价（eltdx 分批，实测 20 只/批 1~3s），补上后 enriched 优先用权威价、理论价仅兜底对账 |
| D6 | 已有分区 schema 漂移未统一 | 本会话普查 | **仍待办（范围已收窄）** | 2026-11-06 audit：19 表 / 38,283 文件 / 3 表最近分区漂移 / 0 错误。新写入已由 registry 归一；待处理的是历史分区：`kline_daily` 6492 个缺 `quote_ts`、`kline_etf_daily` 5444 个缺 `source`、`kline_index_daily` 1990 个缺 `quote_ts`。先决定是否回填，禁止无备份全量重写 |
| D7 | **`ext_market_mood` 的涨停/跌停/炸板三列映射错位**（P0，文档未记载） | 本架构审核（2026-11-05 实测） | **已解决（2026-11-05）** | 11-05 落盘 `limit_up=77 / limit_down=86 / broken=0`，而明细 `ext_limit_board` 是 84 / 0 / 49，本地全量日K按理论价判定是收盘涨停 86 / 跌停 0 → **上游 N005 才是收盘涨停、N006 才是收盘跌停**，`scripts/ops/eltdx_gateway.py:191-193` 却把 N005→`limit_down`、N006→`broken`；N004 语义未证实（76/126/77 对不上任何口径），**不可当涨停数用**。10-30 独立复核同样成立（N005=49 ↔ 本地 49）。影响：1703 个分区全错；`rg ext_market_mood backend/app` 显示**后端目前无消费方**（只有健康检查），属"表错未暴露"。整改（已用 54 日全市场判定验证，MAE：涨停 0.69 / 跌停 1.07 / 炸板 1.13）：`limit_up ← N005`、`limit_down ← N006`、`broken ← 明细 count(limit_type==3)`；N004 不落库；raw summary 原样另存。验收：11-05 = **86/0/49**，回补后与本地全市场判定 MAE ≤ 1.5 只/日 |
| D8 | **ETF 复权因子只覆盖 8.3%**（193/2251 可交易只、266 行） | 本架构审核 | **部分完成（2026-11-06）** | 代码 `etf_adj_factor_derive.py` 已实现并部分落库：212 行 legacy + 54 行 derived = 266 行 / 193 只；17 行仍在 `review_needed.json` 待人工复核。2026-07-01 前 LGDB 不提供 ETF `pre_close/pct_chg`，不能反推，必须保留已知缺口。验收：复核清单处理完成，`adj_factor_etf` 覆盖 ≥99% 可交易 ETF；抽分红日验证前复权连续 |
| D9 | **股票表边界双向不齐**：`kline_daily_ext` 混入 100 只 `16xxxx` LOF，`kline_daily` 又缺 50 只（`920xxx` 北交所新股等） | 本架构审核 | **仍待办（2026-11-06 复核）** | 11-05：`daily=5570`、`ext=5621`，daily-only 50、ext-only 101。根因：LGDB ext 按“股票+基金”混口径返回，新股又可能暂时不在 ext；两表无交集校验。整改：ext 落盘按 `instruments` 白名单过滤，`16xxxx` LOF 分流 ETF，加三表 symbol 差集断言。验收：差集为空或只剩 `known-gaps.yaml` 白名单；人为删除 10 只 symbol 能被 `data_integrity` 报出 |
| D10 | **`pre_close` 三方口径不一致，除权日必错（最大 28pp）** | 本架构审核（2026-11-05 探针复核） | **部分完成（2026-11-05）** | 10-19：`002149` 本地 ext `pre_close=30.06` / LGDB 源 `30.01` / `close/(1+pct/100)` 反推 `30.01`；`688610` 本地 `113.00` vs 源 `80.57`。实测「`|close/pre_close-1-pct_chg|>0.05pp` 的行」与当日 `adj_factor` 除权事件**集合完全相等**（16 vs 16、17 vs 17）→ 不是脏数据，是 `pre_close`=原始昨收、`pct_chg`=按除权参考价。影响：任何直接用 `ext.pre_close` 算涨跌幅/涨跌停/振幅的代码在除权日错。整改：加 `ref_close = close/(1+pct_chg/100)` 列。验收：除权日 `|close/ref_close-1-pct_chg|` < 0.01pp |

---

## 二、P1 —— 观测与体检（能抓到上面这些问题，但现在抓不到）

| # | 待办 | 来源 | 状态 | 说明 / 验收 |
|---|------|------|------|------------|
| M1 | 健康检查加 H2/H3 判据（列必需性 / 历史漂移） | 用户提议 + 本会话核实 | **部分完成（2026-11-06）** | `schema_registry.py` + `schema_audit.py` 已能做最近 N 分区列必需性/列序/类型检查，但尚未接入 `system_health_check.py`。H2/H3 的判据和测试可复用现有 audit，不要再写第二套扫描 |
| M2 | 健康检查加 H1 判据（表覆盖双向对账） | 同上 | **仍待办** | 磁盘「有 parquet 的表集合」== 字典登记表集合。**不能用「data/ 目录数相等」**：data/ 有 44 个目录，含 logs/archive/cache/job_store/user_data/research/paper/strategies 等非表产物；`data/cache/fuyao/` 另有 3 个源缓存 parquet |
| M3 | `data_integrity` 对品种丢失完全无感 | 本会话核实 | **仍待办（已被 data_health 暴露）** | 实跑 `scan_recent_integrity(Path('data'), lookback_days=10)` 返回 **0 issues**；`inspect_daily_partition` 对 kline_etf_daily 11-04、kline_index_daily 11-04/11-05 全返 `None`。`data_integrity.py:166-214` `_partition_problem()` 只查文件可读/schema/`invalid_daily_rows`/行数非零，**从不比对品种覆盖** → 自动修复链路永不触发。验收：造一个丢品种分区，`scan_recent_integrity` 能报出 |
| M4 | 数据字典补全 9 张表 | 用户提议 + 本会话核实 | **仍待办** | `docs/data-dictionary.md` §四 只登记 **17 张表**，磁盘有 parquet 的表 **26 张**，缺 9 张（非用户估计的 10 张）：`instruments`(5890行13列)、`instruments_etf`(2269行4列)、`instruments_index`(599行4列)、`mainline_history`(92655行11列)、`regime_history`(6503行29列)、`trading_calendar`(5101行4列)、`kline_etf_minute`(445分区9列)、`ext_data/ext_limit_board`(2529分区15列)、`ext_data/ext_market_mood`(1703分区14列)。**必须走现成生成器 `docs/scripts/gen_data_dict.py`**（文档明写「不要手改表格」）：扩 `TABLES` + 支持三种布局（`date=*/part.parquet`、`part.parquet`/`all.parquet`、`timeseries/date=*/part.parquet`）+ 补「分区起止范围」输出 |
| M5 | `repair_daily_partitions.py` 退出码失效（记忆记为待修，实测已正常） | `.workbuddy/memory/2026-11-05.md` | **已解决** | 实跑 `--audit --last 4 --tables kline_etf_daily` → 4 个 REGRESSION，**EXIT=1**。此前「EXIT=0」的记录有误 |
| M6 | gtimg ETF 分钟拉取失败无日志 | 本会话核实 | **已解决（2026-11-05）** | 日志只有汇总 `gtimg ETF 分钟拉取: ok=2xxx failed=7x~17x`，**逐只失败清单与失败原因从不落日志** → D1 无法定位到具体品种。验收：日志含失败 symbol 列表与原因分类 |
| M7 | **`/api/data/status` 的"覆盖数"= 维表数，不是落盘数** | 本架构审核 | **代码完成，待重启验证（2026-11-06 下午）** | `symbols_expected` 已改为与 `data_health.expected_symbols()` 同一可交易分母，并新增 `symbols_raw_expected` / `symbols_excluded`；股票覆盖数改为「最新分区 ∩ 可交易分母」。定向测试 20 passed。运行中的服务尚未重启，`/api/data/status` 线上字段仍需 N0-1 验证 |
| M8 | **能力矩阵缺少三态**（capable / scheduled / landed） | 本架构审核 | **仍待办** | 声明 `financial=fuyao usable=True`、`/api/financials/status available=true`，但 `data/financials/` **0 文件**（`auto_schedule=False` 只支持手动）；`fund_nav` 只有 **190 行 = 15 只 × 15 日**。`data/capabilities.json` 只登记 TickFlow Free 档 2 项，能力信息散在 3 处且互不校验。验收：无数据时 `available=false, reason="never_pulled"`；`landed` 由磁盘探测得出 |
| M9 | **schema 列序变化专项**（D6 的补充，比"列数不同"更危险） | 本架构审核 | **部分完成（2026-11-06）** | 写前归一、registry 契约和 audit 已完成；新写入不会继续制造列序漂移。历史列序漂移仍在，读侧必须继续使用具名 `select` / 兼容扫描，不要按位置 concat |
| M10 | 文档漂移修正 | 本架构审核 | **部分完成（2026-11-06）** | 已修 `ext_market_mood` 实际路径、schema §6.3、`docs/data-dictionary.md` 的 `pre_close` 口径和 `docs/data-structure.md` 的 N004/N005/N006 说明；仍需扩数据字典生成器覆盖范围并清理历史快照计数 |
| M11 | 上游 summary 不稳定，需落 raw 快照 | 本架构审核 | **仍待办** | 11-05 同一日期同一参数两次调用 `f10.limit_up_down_list(include_summary=True)`，`N010/N012/N014` 先返回 `34/16/34`、后返回 `17/8/17`（落盘是后者）。涨停数两次一致。整改：落盘时同时保存 raw summary JSON + `fetched_at`，否则事后无法判断哪次对 |
| M12 | 维表缺 `status`，覆盖率分母天然虚高 5.3% | 本架构审核 | **dry-run 完成（2026-11-06 下午）** | 已实现 `instrument_status.py` + `scripts/ops/derive_instrument_status.py`：股票 dry-run `tradable=5726`（排除 63 退市 + 101 长期停牌 ST）、ETF `tradable=2251`（排除 18 认购款）、指数不推导停牌。尚未写盘；写盘前需同时接 `sync_instruments` / `save_etf_instruments` 写入链路，否则下次维表同步会覆盖 status 列。`trading_calendar` 的 `is_open` 问题仍未处理 |
| M13 | LGDB 读路径要按表适配**日期 key 格式**，且空 body 是**成簇**的 | 2026-11-05 探针复核 | **仍待办** | ①同一 KV 内 `日k:513100:20261105`（紧凑）但 `基金净值:518880:2026-11-03`（带横线），照抄日k 格式查净值**永远返空**；②`日k:002149` 连续 4 次请求全部空 body，紧接着同批 7/7 正常 → 现有"单次重试"会连穿，应改「连续 N 次空 → 退避 2s/5s/10s」并记录 symbol+date+表名。另：`基金净值` 全表仅 **60 键 = 15 只 × 4 日**，全市场净值不在 LGDB |

---

## 三、P1 —— 调度 / 运维遗留（`docs/handoff-2026-10-21.md` §3 + `docs/health-check-stale-assertions-2026-10-21.md` §五）

| # | 待办 | 优先级 | 状态 | 说明 / 验收 |
|---|------|:-:|------|------------|
| O1 | `~/.hermes/scripts/system_health_check.sh` 指向已删目录 | P0 | **已解决** | 已改为走 `${TSP_HOME}/scripts/trading/scripts/system_health_check.sh`，实测文件内容正确 |
| O2 | `reprobe_capabilities` 24×7 每小时探数据源缺会话守卫 | P1 | **仍待办** | 非交易时段纯浪费。需加 `not_in_session` 守卫（脚本在 `backend/app/jobs/daily_pipeline.py` 内） |
| O3 | 新闻链 10 个 job → 3（按 slot 串行，任一步失败整段跳过） | P2 | **仍待办** | 现在是散装 job，失败后互相不知道 |
| O4 | 3 条暂停 Hermes job 仍写旧路径 `projects/trading` | P3 | **仍待办** | `9010bca25379` 雷达周报、`7ca1179295a6` 16:00 新闻采集、`7bf81272f10f` 16:15 新闻分析。当前 disabled 所以不报错，**恢复前必须先改路径**；是否恢复由用户拍板 |
| O5 | `daily_board_review_v6.py` 一天跑两次（14:50 / 19:00） | P4 | **仍待办** | 是否合并待用户拍板 |
| O6 | `memory_audit.py` 体检复核 | P5 | **仍待办** | 之前报 WorkBuddy 计数异常，需复核 `workbuddy.automations.undeleted` 探针是否误判。改路径/迁机/改端口后必须跑一次 |
| O7 | 3 项过期断言待用户决策后统一修改 | — | **仍待办** | 死 sqlite ×2、weekly_vacuum ×1（`docs/health-check-stale-assertions-2026-10-21.md:187`）。注：`weekly_vacuum.py` 在仓库中**已不存在**、`trading_data.db` 已在回收站 → 建议按删除处理 |
| O8 | `系统: crontab 或 hermes cron 任务存在` 改为校验 APScheduler `tb_opening_call` | — | **仍待办** | `docs/health-check-stale-assertions-2026-10-21.md:188` |
| O9 | `config.py` 的 `DB_PATH` 默认值与 10 个引用废路径的脚本待梳理 | — | **仍待办** | 实证仍在引用已不存在的 `/Users/admin/projects/data/trading_data.db`：`scripts/trading/scripts/backfill_minute_klines.py:18`、`m3_live_signal.py:97`（注释亦承认「早已不存在」）；`config.py:18` 已改注释 |
| O10 | `.venv-apple` 需重建脚本（当前仅手工建立，未入库） | — | **仍待办** | 建议补 `scripts/trading/.venv-apple/` 构建说明 |
| O11 | `~/.hermes/scripts/` 下 15+ wrapper 硬编码旧路径 | — | **部分完成** | 交接文档要求「先只修被启用的那条，别批量乱改」。O1 已修；其余对应 job 多已停用/删除 |

---

## 四、P1 —— 任务归属与调度形态待拍板（`docs/cron-inventory-2026-10-20.md` §5）

| # | 决策点 | 状态 | 说明 |
|---|--------|------|------|
| C1 | D1：21 条镜像 job 怎么清（WorkBuddy 27 条 PAUSED + Hermes 30 条 disabled） | **待拍板** | 建议：一次性软删/归档（TSP 已全量承接且唯一在跑） |
| C2 | D2：TradingAgents 更新检查放哪（Hermes 失效版 / WorkBuddy 正常版） | **待拍板** | 与 TSP 数据无关；建议留 WorkBuddy 停 Hermes |
| C3 | D3：A 股周末交易复盘放哪（现在只在 WorkBuddy 周六 10:00 微信推送） | **待拍板** | 读数据指向 TSP、发微信指向 WorkBuddy，建议留 WorkBuddy |
| C4 | D4：HFC 发布监控（10:00/22:00）三处痕迹实际无人跑 | **待拍板** | 确认不要就三处一起清 |
| C5 | D5：数据采集日报 18:50 并入 TSP 还是废弃 | **待拍板** | `docs/task-matrix-2026-10-20.md` 附录 A 实证：这是三件待定任务里**唯一值得留**的，但有两个误报毛病需修：① 脚本 `ssh root@10.10.10.10` 查同步器，而 LGDB 主源 10-14 已迁到 `.15` → 永远 inactive；② 「近三天」按自然日算，周一/节后会把正常周五数据判 ❌ |
| C6 | B14：全行情 ETF 动量扫描 `market_scan.py` | **建议放弃** | 附录 A 实证：逻辑值钱但工程是半成品，且 **`market_scan.py` 现在已不在仓库**（`ls` 无此文件）→ 实为已归档/删除，闭环 |

---

## 五、P2 —— 二开台账未启用项（`docs/secondary-development-changelog.md` §5 / §8）

| # | 待办 | 状态 | 说明 |
|---|--------|------|------|
| E1 | A2 未启用：`realtime_quotes_enabled=false`（`data/user_data/preferences.json:8` 已确认），缓冲恒空 | **仍待办** | 启用前须走准入清单：数据前提、241 根桶口径、内存峰值、`/api/intraday/status` 自检 |
| E2 | A3：`ext_hy_ths` / `ext_gn_ths` 快照未拉取时两列显示 `—` | **已解决** | 实测 `data/ext_data/ext_hy_ths/part.parquet`(5583行5列)、`ext_gn_ths/part.parquet`(5586行5列) 均已存在 |
| E3 | A7 默认关；本机分钟源 TickFlow Free 档无分钟权限 | **仍待办** | 建议切 `lgdb` 分钟源后再启用 |
| E4 | 25 个种子策略去留 | **仍待办** | `data/strategies/custom/` 现存 **26 个 .py**，且**无任何 `.seeded_v1` 标记**（`ls *.seeded_v1` → 0）。保留→直接可用；不保留→删 .py 但必须保留 `.seeded_v1`（否则重启复活） |
| E5 | A6 配置项外置到 preferences | **仍待办** | 二开台账 §5「未做」项 |
| E6 | `_load_ext_value_maps` 上移服务层 | **仍待办** | 同上 |
| E7 | A4/A6/A9 类通用改进提上游 PR（需定远端目标与 PR 流程） | **待拍板** | 上游 GH #473/#475/#480 已自行修复 → A4/A9 类改进仍可提 PR |
| E8 | 数据布局守卫的 CI 局限：`test_no_year_partition_in_repo_data` 在 `data/` 缺失时 `skip` | **仍待办** | 无 `data/` 环境靠同文件其他用例兜底，但需知悉 |
| E9 | `test_no_year_partition_in_repo_data` 等既有 skip 项按需补 | **仍待办** | §8 原文条目 |
| E10 | `docs/secondary-development.md` 「尚未实现、只能在真实需求出现后增加的能力」：更多页面局部插槽 / 候选过滤·评分·风控·回测成本后端业务策略接口（`PositionSizingPolicy` 已实现）/ 配置 schema 迁移注册表 | **按需** | 明确「出现真实用例后才能增加，不能提前假设 API 存在」 |

---

## 六、P2 —— 代码内明确未实现的能力

| # | 位置 | 未实现内容 | 状态 |
|---|------|-----------|------|
| C7 | `backend/app/services/abnormal_moves.py:10` | 「10 日内 4 次同向异常波动」情形（科创板 3 次）需事件计数，**暂未实现** | **仍待办** |
| C8 | `backend/app/strategy/monitor.py:1204` + `monitor_rules.py:284-288` | `scope=sector` 板块 JOIN 未实现：监控规则会退化为「全市场」，或直接 `raise ValueError("scope=sector 暂未支持(板块 JOIN 未实现)…")` | **仍待办** |

---

## 七、P2 —— eltdx 接入待拍板（`docs/eltdx-integration-plan.md` §6）

| # | 问题 | 建议 |
|---|------|------|
| X1 | 第一批落库做哪几项？ | **只做 P0 两表**（涨停明细 + 市场情绪），跑通「网关→定时拉取→Parquet→前端可见」整链后再定 P2 三项（数据量最小、价值最高、失败成本最低） |
| X2 | 回补深度：涨停明细从 2016-06-01 起全量（约 20 万行，分段约 15 分钟）还是只近 2 年？ | 待用户定 |
| X3 | 财务三表要不要接？ | 接了还要再做一层 T0xx → 五表派生指标映射（独立工作量），建议单独立项 |
| X4 | 资金流：eltdx `money_flow.daily` 主净额能否替代现在 `api/moneyflow.py` 走的 LGDB 桥 3021？ | 待用户定 |
| X5 | LGDB mydb：改成「ext_data 落 Parquet + 可选只读镜像过去」是否同意？ | 待用户定 |
| X6 | **AxData（`electkismet/AxData`）要不要接、接哪几个域？** 实测：256 接口 / 8 源，纯 Python，代码 Apache-2.0（数据侧声明禁商用）。LGDB 空表的域（财务三表、分红、股本股东、公告、研报、龙虎榜/两融/北向）它都能补 | 见 [`docs/data-source-capability-matrix.md`](../data-source-capability-matrix.md)。建议 P0 只接「LGDB 空表」的 6 个域，以 sidecar(8666) 方式部署，复用 eltdx 网关模式；**不替换 LGDB 全市场日更** |

---

## 八、P2 —— 设计稿阶段、尚未开工（整块工作，非缺陷）

| 文档 | 状态 | 说明 |
|------|------|------|
| `docs/paper-trading-plan.md` | **设计稿（未实现）** | 目标形态与实现路径供评审；§4 撮合规则「必须逐条测试」、§10 测试矩阵、§11 分期与工作量 |
| `docs/factor-system-design.md` | **设计提案（尚未实现）** | L-REG/L-DSL/L-UNI/L-NEU/L-INF/L-MET/L-CMP 七层；「凡标注【设计】的条目是目标契约，**不得当作已存在的 API 导入或调用**」 |
| `docs/factor-platform-plan.md` | 部分已实现 | 依赖 L-REG 注册表 / DSL 编译器 / FactorCompositeSpec |
| `docs/robust-optimizer-plan.md` | 待分期 | §8 落地阶段（每阶段独立提交、独立验证） |
| `docs/open-platform-plan.md` | V1/V2 ✅、**V3/V4 待做** | V3 钩子契约 + 模拟盘拆分试点（当前反向 import 30 处，先立契约再搬）；V4 市场级过滤契约（按需，触发条件是第一个真实第三方择时数据集出现） |
| `docs/backend-data-performance-plan.md` | §2/§3/§4 **待测** | 扩展表按范围读取减少无用数据 / 日 K 流式同步减少临时文件读写 / 扩展表更新与历史计算减少全量重复工作 |
| `docs/auto-strategy-lab-plan.md` | P1/P2a/P2b/P2d/P3 ✅、**P2c 按需默认不做** | — |

---

## 九、P3 —— 开放面遗留风险（已登记，非缺陷）

| # | 待办 | 来源 | 说明 |
|---|------|------|------|
| R1 | `strategies` 前缀过宽：只读 Token 可拉全部策略源码 | `.workbuddy/memory/DECISIONS.md:31` | 开放面规则是前缀语义（`path == prefix or path.startswith(prefix + "/")`），`("GET","/api/strategies",...)` 连带开放 `/{id}`、`/{id}/source`、`/{id}/bundle`。**注意：开放面加规则必须用全路径** |
| R2 | `position-policies` POST 落盘即 exec，唯一防护是 AST 黑名单 | 同上 | — |
| R3 | `full_minute` 路由语义有问题：当前 `data/user_data/preferences.json` 把 `full_minute_data_provider` 指向 `lgdb`，但 lgdb 当日恒空 | `AGENTS.md` 数据源分工表 | 验收：`/api/intraday/status` 与实际落盘一致 |

---

## 十、已解决 / 可关闭（本轮核实结论）

| # | 原待办 | 核实结论 |
|---|--------|---------|
| X | 前端 vitest 2 个遗留失败（`neighborPrefetch` / `DimensionMembersDialog` 用 `node:test` 写法） | **已解决**：实跑 `npx vitest run src/lib/neighborPrefetch.test.ts src/components/DimensionMembersDialog.test.ts` → **2 passed / 5 tests passed**。两个文件现在 `import { test } from 'vitest'`。可关闭 MEMORY 遗留待办① |
| Y | `scripts/trading/.venv` 是 Linux venv，`python3.11` 不存在，9 个 `_venv_py` job 全挂 | **已解决**：`scripts/trading/.venv/bin/python3` → 3.11.15 macOS 版 |
| Z | `hermes_scripts/*.sh` 等 76 个文件硬编码 `/vol1/1000/appdata/tsp`，8 个 `_bash` job 受影响 | **基本解决**：现仅剩 **2 个**文件命中该路径 |
| W | `weekly_vacuum.py` 建议删除 | **已解决**（已不在仓库）；`trading_data.db` 已在回收站 |
| V | `market_scan.py` 依赖 `/vol1/.../etf_v7/common.py` 跑不起来 | **已解决**（脚本已不在仓库，等于已放弃，见 C6） |
| U | 裸 6 位代码 → symbol 无统一入口（4 处真错） | **已解决**：2026-11-05 收口为 `backend/app/services/symbol_codec.py` 唯一入口，5 处调用点改造，全量 4610 passed，已提交 `458ad2a5` |
| T | D7 `ext_market_mood` 三列映射错位 | **已解决（2026-11-05 21:40）**：网关改为 `N005→limit_up`、`N006→limit_down`、明细派生 `broken`；1703 分区离线重排；线上 `/market-mood` 返回 86/0/49；迁移后 MAE 0.71/1.10/1.10；备份在 `data/backup-staging/ext_market_mood-before-r1-20261105.tar.gz` |
| S | M6 gtimg/fuyao 失败清单不落日志 | **已解决（2026-11-05）**：`intraday_persist._fetch()` 与 `fuyao/provider.get_index_daily()` 现输出失败 symbol（截断 50 只） |
| Q | M7 `/api/data/status` 覆盖数 = 维表数 | **已解决（2026-11-05）**：改读最新分区实际 symbol 数，新增 `symbols_expected`；线上验证 `daily 5570/5890`、`etf 2182/2269` |

---

## 十一、本会话遗留的工程状态（非缺陷，但是开工前的前置）

| # | 事项 | 说明 |
|---|------|------|
| E13 | **本轮未提交文件（截至 2026-11-05 21:40，共 14 个）** | 分支 `main`，HEAD `3cf0f817`（已推 origin）。修前遗留：`M backend/app/jobs/daily_pipeline.py`、`M backend/app/services/index_sync.py`、`M backend/app/services/pipeline_state.py`、`M backend/app/tickflow/repository.py`、`M backend/tests/test_pipeline_state.py` + 4 个未跟踪（`daily_partition_audit.py`、`test_daily_partition_audit.py`、`test_daily_pipeline_retry_target.py`、`scripts/ops/repair_daily_partitions.py`）。本轮新增：`M scripts/ops/eltdx_gateway.py`、`M backend/tests/test_eltdx_gateway_contract.py`、`M backend/app/price_limits.py`、`M backend/app/services/intraday_persist.py`、`M backend/app/plugins/fuyao/provider.py`、`M backend/app/api/data.py` + 3 个新文件（`test_price_limits_ref_close.py`、`etf_adj_factor_derive.py`、3 份 docs）。**建议一次提交并用 `git show` 复核** |
| E11 | `docs/data-source-landing-map.md` §5「写语义白名单」标 ⚠️未做 | 日K 只允许 merge 写、出现覆写即 FAIL。**注意**：`flush_live_daily_asset` 是现役覆写路径（本轮已给它加容量守卫），直接禁掉会打断盘中日K落盘，需先确认调用方语义再动 |
| E12 | codex CLI 可作子代理 | `/Users/admin/.local/bin/codex`（codex-cli 0.160.1），`codex exec --skip-git-repo-check --sandbox read-only -C <dir> "<prompt>"` 已冒烟通过（模型 group/dsv4flash，provider magpie，approval never）。**副作用命令（如 `--repair` 实跑）须主会话确认，其结论不作为完成标准**。macOS 本机无 `timeout` 命令 |

---

## 十二、2026-11-06 增量交接待办

| # | 待办 | 状态 | 验收 / 备注 |
|---|------|------|------------|
| R9 | schema registry + 写前归一 | **部分完成** | 19 表 registry、仓库写前归一、audit 已完成；全分区变体数=1 未完成 |
| R10 | data_integrity 接入 coverage / schema / 跨表差集 | **未完成** | 先造“删除 10 只 symbol”的分区，确保 `scan_recent_integrity()` 能报出 |
| N0-1 | 重启服务验证 `/api/data/status` 新字段 | **待用户批准** | 当前进程未加载本轮代码，API 字段为空 |
| N0-2 | 统一 `symbols_expected` 与 health 分母 | **待办** | 股票 5827、ETF 2251；保留裸维表数和排除数 |
| N0-3 | 维表 `status/is_tradable/source_coverage` | **待办** | 不删除历史维表行；先 dry-run |
| N0-4 | 股票三表 symbol 边界 | **待办** | daily/ext 差集 50/101；LOF 分流 ETF |
| N0-5 | ETF ext/daily 覆盖 | **待办** | 当前 ext 1954/2149；按缺口分类修复 |
| N1-1 | 历史 schema 迁移策略 | **待拍板** | 禁止无备份全量重写；先决定最近 3 年还是全历史 |
| N1-2 | 17 行 ETF 复权复核 | **待办** | `data/adj_factor_etf/review_needed.json` |
| N1-3 | H1/H2/H3/H4 接入 `system_health_check.py` | **待办** | 复用 `schema_audit.py` / `data_health.py` |
| N1-4 | 数据字典与文档漂移 | **待办** | `kline_daily_ext.pre_close`、N004/N005/N006、生成器覆盖 26 表 |

## 十三、建议的动手顺序（2026-11-06 修订）

> 2026-11-05 的顺序中 D3/D4 已失效，不再作为执行依据。以交接文档为准。

1. **N0-1**：用户批准后重启服务，验证 `/api/data/status` 真正返回 health。
2. **N0-2 + N0-3**：先统一分母，再把维表状态落库；这是后续所有覆盖验收的基础。
3. **N0-4 + N0-5**：修股票三表边界和 ETF ext/daily 覆盖。
4. **N0-6 / R10 + N1-3**：把覆盖、schema、跨表差集接入 `data_integrity` 和系统健康检查。
5. **N1-1**：再决定历史 Parquet 是否迁移；迁移前必须备份、dry-run、逐表验证。
6. **N1-2 + N1-4**：处理 ETF 复权复核清单和文档/字典漂移。
7. **D8/D6/D9 的剩余数据修复**：按新验收逐项推进，不要按旧 D3/D4 重算或裁列。
8. **M8/M13、O 系列、C 系列、X 系列**：能力矩阵、LGDB 重试、运维拍板、AxData sidecar 独立立项。
