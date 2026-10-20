# 定时任务级矩阵（任务 → 谁有 → 还有没有用）

- 盘点时间：2026-10-20 22:5x（数据为当时实测）
- 机台：10.10.10.3（nuc10 / macOS）
- 去重口径：**按"任务"合并，不按"注册条目"**。同一个任务在多个调度器各注册一份就算一条，用三列打勾标出谁有。
- 结果：100 条注册 → **50 件独立任务**（TSP 32 / Hermes 38 / WorkBuddy 30 / launchd 0 业务定时）
- 配套可交互版本：`docs/task-matrix-2026-10-20.html`（可筛选、可勾决议、可导出 CSV）

## 图例

- ✅ = 有这份注册；— = 没有
- 建议一列的口径：
  - **保留 TSP** —— 跑在 TSP 进程内（要读 DB/parquet/LGDB/实时行情，跨进程会撞锁读到半成品）
  - **保留 Hermes** —— 元监控 / 跨进程巡检 / skill 治理，不能放被监控进程里自监控
  - **归档** —— 被上面某一项实质覆盖，留着只会让"哪个是真源"继续模糊
  - **删除** —— 目标已不存在（脚本删了、目录删了、活干完了）
  - **待定** —— TSP 侧没有对应实现，需要你拍板"还要不要"

---

## A. 数据采集与加工（17 件）

| # | 任务 | 任务描述 | 时点 | TSP | Hermes | WB | 建议 |
|---|---|---|---|---|---|---|---|
| A01 | 盘前维表刷新 | 刷 `instruments` 维表（代码/名称/板块映射），供全天解析用 | 交易日 09:10 | ✅ `pre_market_instruments` | — | — | 保留 TSP |
| A02 | 日线管道 | fuyao daily dump 落库 + 缓存刷新 | 交易日 15:35 | ✅ `daily_pipeline` | — | — | 保留 TSP |
| A03 | 盘口深度定版 | 收盘盘口快照定版（卖完就冻住） | 交易日 15:02 | ✅ `depth_finalize` | — | — | 保留 TSP |
| A04 | 分时缓冲落盘 | 盘中分时 buffer 周期写盘，防进程崩了丢数据 | 每 5 分钟 | ✅ `intraday_buffer_persist` | — | — | 保留 TSP |
| A05 | 收盘分时定版 | 收盘后最后一次分时落盘 | 交易日 15:31 | ✅ `intraday_buffer_persist_final` | — | — | 保留 TSP |
| A06 | 数据源能力重探 | 探 fuyao / LGDB / ETF 各源可用性与档位 | 每 60 分钟 | ✅ `reprobe_capabilities` | — | — | 保留 TSP |
| A07 | 情绪数据采集 | akshare 拉情绪/资金类指标 | 交易日 15:35 | ✅ `tb_akshare_1535` | 已归档 | ✅（PAUSED） | 保留 TSP |
| A08 | 情绪数据二次采集 | 收盘后补采，修盘中缺失 | 交易日 22:06 | ✅ `tb_akshare_2206` | — | — | 保留 TSP |
| A09 | 远程辅助行情采集 | 板块/概念/大盘/北向（远程 stockdb） | 交易日 15:35 | ✅ `tb_remote_aux_1535` | 已归档 | ✅（PAUSED） | 保留 TSP |
| A10 | 远程辅助行情预采集 | 14:50 报告先用的预采版，15:35 正式跑覆盖 | 交易日 14:45 | ✅ `tb_precollect_1445` | 已归档 | ✅（PAUSED） | 保留 TSP |
| A11 | 远程辅助行情二次采集 | 收盘后补采 | 交易日 22:20 | ✅ `tb_remote_aux_2220` | — | — | 保留 TSP |
| A12 | 两融数据采集 | `collect_margin.sh` 两融余额 | 交易日 18:10 | ✅ `tb_margin_1810` | 已归档 | ✅（PAUSED） | 保留 TSP ⚠️脚本仍硬编码 `/vol1` |
| A13 | 早盘净值采集（QDII） | 远程 stockdb 补采 QDII 净值 | 交易日 09:13 | ✅ `tb_nav_morning` | 已归档 | ✅（PAUSED） | 保留 TSP |
| A14 | 5 分钟 K 线采集 | 从远程采 5 分钟 K | 交易日 15:10 | — | 已归档 | — | 归档（TSP `minute_refresh` + `intraday_persist` 已覆盖） |
| A15 | 日 K 线增量采集 | 远程增量拉日线 | 交易日 18:00 | — | 已归档 | — | 归档（`daily_pipeline` 已覆盖） |
| A16 | 每周数据库 VACUUM | SQLite 体积回收 | 周日 02:00 | — | ✅（已删） | — | **已删除**（目标库 0 字节且在回收站） |
| A17 | 数据采集日报 | 核 9 张 LGDB 表当天是否到位 | 交易日 18:50 | ✅ `tb_collect_report`（新迁） | 已归档 | — | **已迁 TSP** |

## B. 新闻、信号与报告（22 件）

| # | 任务 | 任务描述 | 时点 | TSP | Hermes | WB | 建议 |
|---|---|---|---|---|---|---|---|
| B01 | 早报素材预采集 | `briefing_materials.sh` 抓早报原始素材 | 交易日 08:25 | ✅ `tb_briefing_materials` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B02 | 早报素材 merge+拆分 | `news_analysis_input.sh` 合并拆分素材 | 交易日 08:30 | ✅ `tb_news_input_0830` | — | — | 保留 TSP |
| B03 | LLM 财经早报 | LLM 出早报（含机会分析） | 交易日 08:35 | ✅ `tb_news_briefing` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B04 | 竞价快报 + 原油夜盘 | `opening_call_report.py` 集合竞价解读 | 交易日 09:30 | ✅ `tb_opening_call` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B05 | 午间扫描 | `midday_scan.py` 上午盘面复盘 | 交易日 11:30 | ✅ `tb_midday_scan` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B06 | 新闻分段采集（上午） | `news_collect_seg.sh` 抓当日新闻分段 | 交易日 14:00 | ✅ `tb_news_seg_1400` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B07 | 新闻素材 merge（盘中） | 素材合并 + 按主题拆分 | 交易日 14:10 | ✅ `tb_news_input_1410` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B08 | LLM 盘中新闻分析 | 盘中新闻 → 影响判断 | 交易日 14:15 | ✅ `tb_news_midday` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B09 | 新闻分段采集（下午） | 盘后新闻分段 | 交易日 18:30 | ✅ `tb_news_seg_1830` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B10 | 新闻素材 merge（盘后） | 素材合并（晚间分析输入） | 交易日 18:40 | ✅ `tb_news_input_1840` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B11 | LLM 晚间新闻分析 | 晚间新闻总结 | 交易日 18:45 | ✅ `tb_news_evening` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B12 | 新闻分段采集（二次） | 收盘后再抓一轮 | 交易日 22:21 | ✅ `tb_news_seg_2221` | — | — | 保留 TSP |
| B13 | 收盘信号合并 | `daily_1450_combined.py` 合并收盘信号 | 交易日 14:50 | ✅ `tb_daily_1450` | 已归档 | ✅（PAUSED） | 保留 TSP；Hermes 3 条归档 |
| B14 | 全行情 ETF 动量扫描 | agent 型，扫全市场 ETF 动量 | 交易日 14:50 | — | ✅（已删） | — | **已删除**（依赖 /vol1 半成品） |
| B15 | 合并复盘 | `daily_board_review.sh` 板块 + 个股复盘 | 交易日 19:00 | ✅ `tb_board_review` | 已归档 | ✅（PAUSED） | 保留 TSP |
| B16 | 财经新闻采集（RSS） | agent 型，抓 RSS 源 | 交易日 16:00 | — | ✅ `7ca1179295a6`（停用） | — | **留 Hermes**（仅修路径） |
| B17 | 财经新闻分析汇总 | agent 型，汇总 → md | 交易日 16:15 | — | ✅ `7bf81272f10f`（停用） | — | **留 Hermes**（与 B16 同进同退） |
| B18 | A 股周末交易复盘 | LLM 周复盘（本周交易 + 板块 + 下周计划） | 周六 10:00 | ✅ `tb_week_review`（新迁） | 已归档 | ✅（PAUSED） | 保留 TSP |
| B19 | 周日雷达周报 | agent 型，周度雷达扫描 | 周日 21:00 | — | ✅ `9010bca25379`（停用） | ✅（已归档） | **留 Hermes**（仅修路径） |
| B20 | 抖音 up 主小时分析 | `douyin_hourly.py`，非股票域 | 08–21 每小时 | — | ✅（已删） | — | **已删除**（与股票链无关） |
| B21 | S10 溢价告警推送 | 10 只 LOF 池溢价率监控，超阈值推 | 每 30 分钟 | ✅ `s10_premium_push` | — | — | 保留 TSP |
| B22 | 定时复盘 | `scheduled_review`，时点走 preferences 配置 | 交易日 15:40 | ✅ `scheduled_review` | — | — | 保留 TSP |

## C. 监控与治理（11 件）

| # | 任务 | 任务描述 | 时点 | TSP | Hermes | WB | 建议 |
|---|---|---|---|---|---|---|---|
| C01 | cron 失败检测重发 | 扫失败记录并重投 | 9–18 每 30 分 | — | ✅ `61389f525628`（启用，ok） | ✅（PAUSED） | 保留 Hermes |
| C02 | 长任务进度看护 | 长任务有变化才报 | 8–23 每 5 分 | — | ✅ `6b2b23bccf68`（启用，ok） | — | 保留 Hermes |
| C03 | 系统健康检查 | 跨进程巡检（CPU/内存/磁盘/端口/VM） | 交易日 16:30 | — | ✅ `7c8efa44a453`（启用，error） | ✅（PAUSED） | 保留 Hermes（需修 error） |
| C04 | SKILL 机械检测 | `cleanup_skills.sh` 技能体积/重复/失效路径 | 每 3 天 03:00 | — | ✅ `dc55e3cefda3`（启用，error） | ✅（PAUSED） | 保留 Hermes（10-19 超时 3600s，疑似与 03:30 抢 git 锁） |
| C05 | Skill 深度分析 | agent 型，技能语义治理 | 每 3 天 03:30 | — | ✅ `d821e0832ae1`（启用，error） | ✅（PAUSED） | 保留 Hermes（prompt 里 venv 路径已删） |
| C06 | TradingAgents 更新检查 | `git fetch` + `rev-list` 比对上游 | 每日 02:00 | ✅（已删） | ✅（已删） | ✅（已归档） | **已删除**（2026-10-20 23:35，不维护该仓库） |
| C07 | 同步 cron 脚本到 trading/cron | 把 Hermes 脚本镜像到 trading 目录 | 每日 00:00 | — | 已归档 | ✅（PAUSED） | **删除**（目标目录不存在） |
| C08 | TSP 记忆/技能体检 | `memory_audit.py` 四类体检（事实探活/记忆陈旧/技能失效/跨 agent 一致性） | 周一 07:30 | ✅ `tb_memory_audit` | — | — | 保留 TSP |
| C09 | PVE 克隆进度推送 | 克隆有变化才报 | 每 5 分钟 | — | 已归档 | — | **删除**（克隆早已完成，纯空跑） |
| C10 | TSP 任务报告每日推送 | 汇总当日任务执行情况推送 | 每日 21:30 | — | — | ✅（已软删） | **已删除**（`deleted_at` 已置） |
| C11 | HFC 发布监控 | 盯 HFC 发布 + 飞书卡片修复 | 每日 10:00 / 22:00 | — | 有脚本未注册 | ✅×2（PAUSED） | **已删除**（三处痕迹已清） |

---

## 汇总

### 按调度器

| 调度器 | 现在 | 目标 | 差额 |
|---|---|---|---|
| TSP APScheduler | 32 → **33** | **33**（全留） | +1（新收 A17） |
| Hermes cron | 38 → **35**（8 启用） | **8**（C01–C05 + B16/B17/B19） | −27 |
| WorkBuddy 自动化 | 30（0 未删） | **0** | −30 |
| launchd | 22 plist | 7 常驻服务 | 只留服务，零业务定时 |
| crontab | 0 | 0 | — |

### 一句话结论

**TSP 管"算"，Hermes 管"看"，WorkBuddy 退出。**
50 件任务里 **33 进 TSP**、**8 留 Hermes**、**7 删除**、**2 归档**、**0 待拍板** —— 归属已全部闭环。

### 已执行的删除（2026-10-20 23:05）

用户拍板：纯 WorkBuddy 独有的 3 件全部删除。HFC 那条实际有四处痕迹，一起清干净：

| 痕迹 | 位置 | 处置 |
|---|---|---|
| HFC 发布监控 10:00 | `workbuddy.db` `14ad658e-…` | 软删（`deleted_at` 置位，`next_run_at` 清空） |
| HFC 发布监控 22:00 | `workbuddy.db` `962ad191-…` | 同上 |
| TSP 任务报告 21:30 | `workbuddy.db` `0890b932-…` | 早已软删，本次仅复核 |
| launchd oneshot | `ai.hermes.hfc.oneshot.restart`（指向已不存在的 `/tmp/hfc_apply_hook.sh`，状态 127） | `bootout` + plist 移至 `~/LaunchAgents-disabled/` |
| 孤儿脚本 | `~/.hermes/scripts/hfc_release_watch.py`（全仓无引用） | 移至 `~/.hermes/scripts/.archive/` |

**未动、也不该动**：`~/.hermes/plugins/hfc-runtime-dependency`（`hermes_feishu_streaming_card` 5.0.3 运行库）与 `ai.hermes.feishu-card.sidecar`（running, pid 562）。HFC = Hermes Feishu Card，这两者是**飞书流式卡片的运行时**，与"发布监控"这个任务同名但毫无关系。删监控任务不影响它。

备份：`~/workbuddy.db.bak-20261020-2305-delete-hfc`（22M）；prompt 全文见 `docs/workbuddy-automations-archive-2026-10-20.md`。

### 归属已定并已执行（2026-10-20 23:20）

**原则：先定归属，再集中执行。不边定边改环境** —— 否则归属一变，已做的改动全要回滚。

| # | 任务 | 归属 | 处置动作 | 状态 |
|---|---|---|---|---|
| A16 | 每周数据库 VACUUM | **删除** | 删 Hermes `ecb46979209c`；`~/.hermes/scripts/weekly_vacuum.sh`、`hermes_scripts/weekly_vacuum.sh`、`scripts/weekly_vacuum.py` 三份全移 `.archive` | ✅ 已执行 |
| A17 | 数据采集日报 18:50 | **迁 TSP** | 新 job `tb_collect_report`（工作日 18:50）；修两个误报源；推 wb_tasks 看板 | ✅ 已执行 |
| B14 | 全行情 ETF 动量扫描 | **删除** | 删 Hermes `8633052571e3`；`market_scan.py` 移 `.archive`。**不重建**：依赖 `/vol1` 的 `etf_v7/common.py`，是半成品 | ✅ 已执行 |
| B16/B17 | 财经新闻采集 RSS + 分析汇总 | **留 Hermes** | 只修脚本路径，继续在 Hermes cron（TSP 无 RSS 抓取层，不值得为它新建） | 待修路径 |
| B19 | 周日雷达周报 | **留 Hermes** | 同上 | 待修路径 |
| B20 | 抖音 up 主小时分析 | **删除** | 删 Hermes `85b206e673b1`；`hermes_scripts/douyin_hourly.py` 移 `.archive` | ✅ 已执行 |
| — | WorkBuddy 27 条镜像 | **全部归档** | 27 条软删（`deleted_at` + `next_run_at=NULL`），**未删总数 0 / 已删 30** | ✅ 已执行 |
| — | WorkBuddy App 本身 | **保留** | 仅作聊天/memory/skill 工具，不再承载任何定时任务 | 保留 |

### 执行明细与验收（23:20）

| 系统 | 动作 | 验收证据 |
|---|---|---|
| Hermes cron | 38 → **35 条**（enabled 仍 8） | `jobs.json` 三条 id 已不存在；备份 `~/.hermes/cron/jobs.json.bak-20261020-2318` |
| 脚本归档 | `scripts/.archive/`：`weekly_vacuum.py`、`market_scan.py`；`hermes_scripts/.archive/`：`douyin_hourly.py`、`weekly_vacuum.sh`；`~/.hermes/scripts/.archive/`：`weekly_vacuum.sh` | 活跃目录零残留 |
| WorkBuddy | 30 条全部 `deleted_at` 置位 | `未删 0 / 已删 30`；备份 `~/workbuddy.db.bak-20261020-2319-archive-mirrors` |
| TSP | trading job 24 → **25** | 日志 `trading scripts jobs registered: 25`，HTTP 200 |
| 新 job 试跑 | `_collect_report()` 手工调用 | `collect_report ok`；`POST /api/wb/tasks → 200`；日志落 `logs/collect_report_2026-10-20.log` |

**新 job 的实测输出**（LGDB 正好掉线，反而验证了修好的诊断是真的）：
```
📉 日K线(LGDB): ❌
   诊断: LGDB 10.10.10.15:7899 不可达: URLError: <urlopen error [Errno 61] Connection refused>
   [修复] LGDB 端点不通，先查 10.10.10.15:7899 上的 stockdb 进程/端口
```
旧版这里会说「stockdb-update.timer=inactive」，指向退役的 `.10`，是**确定的错误答案**；新版指向唯一正确的机器和唯一正确的判断。

**顺带把 A17 的两个误报源修掉了**（补丁留档 `docs/patches/patch_collect_report_20261020.py`）：
1. 诊断从 `ssh root@10.10.10.10 systemctl` 改为**直连 LGDB 端点探活**；
2. 两融/龙虎榜/净值的「近三天」从自然日改为**最近 3 个交易日**（跳周末）；
3. 日 K/5 分钟 K 由二元改成带滞后天数的三态（0 天 ✅ / 1 天 ⚠️ / ≥2 天 ❌）。

### 集中执行前必须先修的两个基础设施问题（阻塞项，尚未动）

这两条不解决，迁进去的 job 也跑不通：

1. 🔴 **`scripts/trading/.venv` 是 Linux 带过来的死 venv**。`python3.11 -> /usr/bin/python3.11` 在 macOS 不存在（本机 3.11 在 `/usr/local/bin`），且 `site-packages` 里全是 `*.cpython-311-x86_64-linux-gnu.so` —— **不是改软链能救的，必须在 macOS 重建**。影响：9 个 `_venv_py` job（nav_morning / opening_call / midday_scan / precollect / daily_1450 / akshare×2 / remote_aux×2）当前全部 `No such file or directory`，实证见 `backend.log` 22:06、22:20 两条 WARNING。重建前这 9 个 job 只能靠 `_bash` 或 `--only` 单独验证。
2. 🔴 **`scripts/trading/hermes_scripts/*.sh` 仍硬编码 `/vol1/1000/appdata/tsp`**。今日 `collect_margin` / `daily_board_review` / `news_analysis_input` / `news_collect_seg` 四个 job `rc=1`，`mkdir` 报 Read-only。

### 顺带发现（不属本表范围，仅记录）

- **LGDB 10.10.10.15:7899 在 23:07 前后掉线**：23:06 还能查到「每日两融」键（最新 2026-10-16），23:12 起 `nc` 报 CLOSED、`curl` 返回 000，主机 ping 正常（.55ms）→ 是 `stockdb.exe` 进程/端口挂了，不是网络。影响分钟 K 与全量分钟读取。
- 两融数据实测只到 `2026-10-16`，缺 10-19/10-20，与 `tb_margin_1810` 因 `/vol1` 硬编码 `rc=1` 吻合 —— 两融确实断了。


## 附录 A：三件待定任务的实证（2026-10-20 23:10）

三个脚本**都在**，随目录一起迁到了 `~/projects/tsp/scripts/trading/scripts/`，只是 Hermes 里的 cron 还指向已删除的 `~/projects/trading`。逐个验过：

### A16 · 每周数据库 VACUUM —— **没用，建议删**

- **做什么**：`weekly_vacuum.py`（24 行），周日 02:00 对 SQLite 执行 `VACUUM` 压缩回收碎片，只有省下 >5% 才写一行日志到 `~/doc/audit/weekly_vacuum.log`。
- **目标库**：`TRADING_DB_PATH`，默认 `~/projects/data/trading_data.db`。
- **实测**：该库**在 `~/.Trash/data/trading_data.db`，0 字节**（8-12 就被挪进回收站）；`~/projects/data/` 目录已不存在。脚本第一步 `os.path.getsize()` 必抛 `FileNotFoundError`；即使文件存在，0 字节也会 `ZeroDivisionError`。
- **根因**：老的 S8 回测/策略体系整条废弃，数据改由 TSP 的 parquet + LGDB 承载，**没有 sqlite 可 VACUUM 了**。
- **结论**：三重死（路径死 + 目标空 + 除零 bug），留它只会制造"周日凌晨报错"的噪音。

### A17 · 数据采集日报 18:50 —— **有用，但得修两处才能信**

- **做什么**：`data_collection_report.py`（180 行）。逐项核对 9 张 LGDB 表当天是否更新到位：板块概念（含行业 90 / 概念 294 计数）、5 分钟 K、情绪、日 K、两融、龙虎榜、基金净值、大盘，最后给一行汇总（🟢 全好／🟡 部分异常／🔴 全挂）。推飞书群。
- **实测（用 `/usr/bin/python3` 直接跑通）**：输出真实可用，当场就抓出 3 项异常 —— 5 分钟 K 与日 K 停在 `20261019`、两融停在 `2026-10-16`、**`stockdb-update.timer=inactive · service=inactive`**。
- ⚠️ **但它有两个会造成误报的毛病**：
  1. **诊断指向错的机器**：脚本 `ssh root@10.10.10.10` 去查同步器，可 LGDB 主源早在 10-14 就迁到 `.15` 了（`lgdb_client.py` 自己写着 `LGDB_URL=http://10.10.10.15:7899`）。查 `.10` 那个退役镜像永远是 inactive → 每次都喊"数据更新未运行"。
  2. **"近三天"按自然日算，不按交易日**：两融/龙虎榜/净值那三项用 `today - 0..2 天`。周一或节后跑，窗口落在周末 → 把明明正常的 10-16（周五）判成 ❌。
- **结论**：**这是三件里唯一值得留的**。建议迁 TSP 做成 job（比 Hermes 更合适：它读的 LGDB 与 TSP 同源），顺手修掉上面两条，再把 TSP 自己的分区完整性并进同一份日报。

### B14 · 全行情 ETF 动量扫描 14:50 —— **逻辑值钱，工程是半成品**

- **做什么**：`market_scan.py`（297 行）。用 **S8 v2c-A 同一套动量逻辑**（15 日加权斜率 + ADX14 分类门槛 + ATR 止损）扫 **22 只行业/主题 ETF 代表**（科技芯片、新能源、医药、消费、酒、证券、银行、军工、有色、煤炭、传媒、游戏、地产基建、通信 5G、港股跨境、红利、6 只宽基），输出 Top N 表（斜率／ADX／量比／量价分／板块）+ 指标口径注释，落 `news/market_scan_{date}.md`。
- **定位**：**独立于 S8 的"机会探测"** —— S8 出不了信号时，用它从全市场找方向。不是重复劳动，是补位。
- **实测**：最后一次成功跑是 **2026-08-10**。两个死点：① cron 指向已删路径；② 脚本头 `sys.path.insert(0, '/vol1/1000/appdata/backtest/etf_v7')` 再 `from common import build_calendar, _weighted_slope` —— **macOS 上没有 `/vol1`，`common.py` 也不在 scripts 目录**，光改路径跑不起来。
- **可救**：NAS 上 `/vol1/1000/appdata/backtest/etf_v7/common.py` **仍在**，把 `build_calendar` 与 `_weighted_slope` 两个函数内联过来即可。
- **结论**：要么花半小时把这两个函数搬进来（顺带把 `S10_CODES` 与 TSP 的 S10 池对齐），要么直接放弃 —— **不建议半死不活地挂着**。

## 附录 B：取证命令（复现本表）



```bash
# TSP 实跑 job 数（以日志为准，不看代码猜）
grep -aE "trading scripts jobs registered" ~/projects/tsp/data/backend.log | tail -1
grep -nE '^\s+\("tb_' ~/projects/tsp/backend/app/jobs/trading_scripts.py

# Hermes 全量
python3 - <<'PY'
import json,os
d=json.load(open(os.path.expanduser("~/.hermes/cron/jobs.json"),encoding="utf-8"))
j=d.get("jobs",d); items=list(j.values()) if isinstance(j,dict) else j
print(len(items), sum(1 for x in items if x.get("enabled")))
for x in items: print(x["enabled"], x["id"], x["schedule"]["display"], x["name"])
PY

# WorkBuddy 全量
python3 - <<'PY'
import sqlite3,os
c=sqlite3.connect(os.path.expanduser("~/.workbuddy/workbuddy.db"))
for r in c.execute("select status,name,rrule,deleted_at from automations"): print(r)
PY
```
