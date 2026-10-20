# 定时任务全量台账与归属建议（10.10.10.3）

- 盘点时间：2026-10-20 20:5x
- 盘点范围：nuc10（macOS 15.8.1）上全部四套调度器 + launchd + crontab
- 本文档只解决**归属**问题（谁该跑在哪里）。执行成败、失败根因另见各系统日志，不在此展开。
- crontab 已于 2026-10-20 清空（原唯一一条为僵尸：`*/5 * * * * /Users/admin/projects/tsp-memory/auto.sh`，目标目录已删），备份 `~/crontab.bak-20261020-2052.txt`。

## 0. 执行结果（2026-10-20 22:35 更新）

| 动作 | 结果 |
| --- | --- |
| crontab 僵尸条目 | 已清空，备份 `~/crontab.bak-20261020-2052.txt` |
| **WorkBuddy 30 条自动化** | **全部下线**：ACTIVE 3 → 0，30 条置 `PAUSED` 且 `next_run_at` 清空；完整快照（含 prompt 全文）见 `docs/workbuddy-automations-archive-2026-10-20.md` |
| A股周末交易复盘 | **迁 TSP**：`app/services/week_review.py` → job `tb_week_review`（周六 10:00）。试跑回补 10-12~10-16 通过：1382 字、素材 5/5 天 |
| TradingAgents 更新检查 | **迁 TSP**：`app/services/tradingagents_check.py` → job `tb_ta_check`（每日 02:00）。试跑 `behind=0`，改为直接 `git fetch` 比较，不再依赖已删的 `trading/scripts/check_update.sh` |
| TSP 任务报告（21:30） | **不迁移**：内容源 `tick-stock-panel` 与 WorkBuddy memory 均已不存在，任务自 10-11 起从未运行 |
| 其余 27 条 PAUSED 镜像 | **不迁移**：2026-09-15 镜像 Hermes 的中间态，职责已由 TSP 承接 |
| TSP trading job 数 | 21 → **23**，重启后 `trading scripts jobs registered: 23` |

**WorkBuddy 下线的直接原因**：`wechatmp` 通道无 webhookUrl/appId/appSecret，accountId 兜底 `wechatmp-passive`，推送走云端 `wechatmpProxy`，本地仅判 HTTP 200 即记 `succeeded`（只代表受理）；绑定二维码是小程序码，消息进小程序会话页而非微信聊天。`weixinClawBot` 虽历史 6 次 `delivered`，但 app.asar 内自动化推送无该通道实现。加上依赖桌面 App 在线、jitter 20~30s，不适合承载定时业务。

> 因此原文 §2 第 3 条「发微信：只有 WorkBuddy」**已作废**：WorkBuddy 的微信推送实际不可用，需要微信通知时应改走飞书（TSP `send_feishu_card`）或其他通道。
>
> D1 / D2 / D3 已随本次迁移闭环；D4（HFC 发布监控三处痕迹）、D5（数据采集日报 18:50）仍待确认。

## 1. 调度层结构

| 层 | 实现 | 真相来源 | 条目数 | 定位 |
|---|---|---|---|---|
| 系统层 | launchd | `~/Library/LaunchAgents`、`/Library/LaunchDaemons` | 22 plist | **只有常驻服务，零 StartCalendarInterval**（唯一周期项 GoogleUpdater 1h） |
| 系统层 | crontab | `crontab -l` | 0（已清） | 已弃用 |
| 应用层 | TSP APScheduler | `backend/app/jobs/*.py` + `data/backend.log` | 29 | 业务主力 |
| 应用层 | Hermes cron | `~/.hermes/cron/jobs.json` | 38（8 启用） | 运维/skill 治理 |
| 应用层 | WorkBuddy | `~/.workbuddy/workbuddy.db` 表 `automations` | 30（3 ACTIVE） | 个人办公 |
| 应用层 | dsh | `~/.dsh/storages`（无 `schedule` domain） | 0 | 无定时任务 |

判据备忘：launchd 层没有业务定时是健康的；一旦在 launchd 里出现 `StartCalendarInterval` 跑业务脚本，等于绕过所有调度器的可观测性。

## 2. 归属判定原则

按优先级从高到低，前两条是硬约束：

1. **数据亲和性** —— 要读 TSP 的 DB / parquet / LGDB / 实时行情快照，就必须在 TSP 进程内跑。跨进程读会撞锁、读到半成品分区。
2. **运行保障** —— 必须无人值守准点执行的任务，只能交给 launchd 常驻进程（TSP / Hermes）。WorkBuddy 自动化依赖桌面 App 在线 + 用户登录态，且实测有 jitter（日志 `jitterMs=396715`，晚约 6 分钟），不能承担交易时点。
3. **投递通道** —— 发飞书群：TSP 有 `send_feishu` / `send_feishu_card`，Hermes 有 `deliver=feishu:oc_...`；进 WorkBuddy 站内：TSP 有 `_push_wb`；发微信：只有 WorkBuddy。
4. **自监控隔离** —— 监控 TSP / Hermes 本身存活的任务，不能放在被监控的进程里，否则一起挂。

## 3. 全量任务清单

### 3.1 TSP APScheduler（29 条，全部启用）

**框架 job（`daily_pipeline.start_scheduler`，8 条）**

| # | job id | 时点 | 用途 | 归属 |
|---|---|---|---|---|
| 1 | `pre_market_instruments` | 工作日 09:10 | 盘前维表刷新 | TSP |
| 2 | `daily_pipeline` | 工作日 15:35 | 日线管道 + 缓存刷新 | TSP |
| 3 | `depth_finalize` | 工作日 15:02 | 盘口深度定版 | TSP |
| 4 | `scheduled_review` | 工作日 15:40 | 定时复盘（preferences 可配） | TSP |
| 5 | `s10_premium_push` | 每 30 分钟 | S10 溢价告警推送 | TSP |
| 6 | `intraday_buffer_persist` | 每 5 分钟 | 分时缓冲落盘 | TSP |
| 7 | `intraday_buffer_persist_final` | 工作日 15:31 | 收盘分时定版 | TSP |
| 8 | `reprobe_capabilities` | 每 60 分钟 | 数据源能力重探 | TSP |

**交易脚本族（`trading_scripts.register_trading_jobs`，21 条）**

| # | job id | 时点 | 脚本/动作 | 归属 |
|---|---|---|---|---|
| 9 | `tb_briefing_materials` | 08:25 | `hermes_scripts/briefing_materials.sh` | TSP |
| 10 | `tb_news_input_0830` | 08:30 | `hermes_scripts/news_analysis_input.sh` | TSP |
| 11 | `tb_news_briefing` | 08:35 | LLM 财经早报（`news_analysis.run_news_briefing`） | TSP |
| 12 | `tb_nav_morning` | 09:13 | `collect_nav_morning.py`（QDII 净值） | TSP |
| 13 | `tb_opening_call` | 09:30 | `opening_call_report.py` 竞价快报 | TSP |
| 14 | `tb_midday_scan` | 11:30 | `midday_scan.py` 午间扫描 | TSP |
| 15 | `tb_news_seg_1400` | 14:00 | `hermes_scripts/news_collect_seg.sh` | TSP |
| 16 | `tb_news_input_1410` | 14:10 | `news_analysis_input.sh` | TSP |
| 17 | `tb_news_midday` | 14:15 | LLM 盘中新闻分析 | TSP |
| 18 | `tb_precollect_1445` | 14:45 | `collect_remote_aux.py` 板块/概念预采集 | TSP |
| 19 | `tb_daily_1450` | 14:50 | `daily_1450_combined.py` 合并收盘信号 | TSP |
| 20 | `tb_akshare_1535` | 15:35 | `akshare_collect.py` | TSP |
| 21 | `tb_remote_aux_1535` | 15:35 | `collect_remote_aux.py` 正式采集 | TSP |
| 22 | `tb_margin_1810` | 18:10 | `scripts/collect_margin.sh` 两融 | TSP |
| 23 | `tb_news_seg_1830` | 18:30 | 新闻分段采集 | TSP |
| 24 | `tb_news_input_1840` | 18:40 | 新闻素材 merge | TSP |
| 25 | `tb_news_evening` | 18:45 | LLM 晚间新闻分析 | TSP |
| 26 | `tb_board_review` | 19:00 | `hermes_scripts/daily_board_review.sh` 合并复盘 | TSP |
| 27 | `tb_akshare_2206` | 22:06 | `akshare_collect.py` 二次 | TSP |
| 28 | `tb_remote_aux_2220` | 22:20 | `collect_remote_aux.py` 二次 | TSP |
| 29 | `tb_news_seg_2221` | 22:21 | 新闻分段采集（收盘后） | TSP |

### 3.2 Hermes cron（38 条：8 启用 / 30 停用）

**启用中的 8 条**

| # | id | 时点 | 用途 | 建议归属 |
|---|---|---|---|---|
| 1 | `61389f525628` | `*/30 9-18 1-5` | cron 失败检测重发 watchdog | **Hermes**（元监控，不能放 TSP） |
| 2 | `6b2b23bccf68` | `*/5 8-23` | 长任务进度 watchdog（有变化才报） | **Hermes** |
| 3 | `6c73cb09a369` | `*/5 * * * *` | PVE 克隆进度推送 | **停用**（克隆任务早已完成，纯空跑） |
| 4 | `7c8efa44a453` | `30 16 1-5` | 系统健康检查 | **Hermes**（跨进程巡检） |
| 5 | `dc55e3cefda3` | `0 3 */3` | SKILL 机械检测 | **Hermes**（skill 治理属其域） |
| 6 | `d821e0832ae1` | `30 3 */3` | Skill 深度分析（LLM） | **Hermes** |
| 7 | `b4138fe24cf2` | `0 2 * * *` | TradingAgents 每日更新检查 | **决策点 D2** |
| 8 | `8ec93828762a` | `0 0 * * *` | 同步 Cron 脚本到 trading/cron | **删除**（目标目录已不存在） |

**停用中的 30 条**（全部是交易链迁移 TSP 后的旧注册，最后运行 10-19）

按用途分组：早报链 3 条（`57aca2b27dec` 8:30、`cd131298ce45` 8:25、`5a024c4a9db4` 数据采集日报 18:50）｜盘中链 6 条（9:30/11:30/14:00/14:10/14:15/14:45×2）｜收盘链 6 条（14:50×3、15:35×3）｜晚间链 6 条（18:10/18:30/18:40/18:45/18:50/19:00）｜夜间采集 3 条（15:10 5分钟K、18:00 日K、18:10 两融）｜周任务 3 条（周日 21:00 雷达周报、周六 10:00 周末复盘、周日 02:00 VACUUM）｜其他 3 条（抖音 up 主每小时、情绪采集 15:35、远程辅助 15:35）。

处置：**整体归档，不再复用**。它们与 TSP 的 21 条一一对应（或已被 TSP 合并），保留只会让「哪个是真源」继续模糊。

### 3.3 WorkBuddy 自动化（30 条：3 ACTIVE / 27 PAUSED）

**ACTIVE 3 条**

| # | 名称 | 时点 | 推送 | 建议归属 |
|---|---|---|---|---|
| 1 | TradingAgents每日更新检查 | 每日 02:00 | 微信 | **决策点 D2** |
| 2 | A股周末交易复盘 | 周六 10:00 | 微信 | **决策点 D3** |
| 3 | TSP 任务报告每日推送（21:30） | 每日 21:30 | 无 | **删除**（`next_run` 停在 10-11，从未执行，cwd 指向已删路径） |

**PAUSED 27 条** —— 2026-09-15 从 Hermes cron 批量镜像而来，prompt 里自带「对应 Hermes 任务 ID xxx」。10-16 之后停跑（10-17 起职责移交 TSP）。

处置：**软删除（`deleted_at`）**。它们不是"备用"，而是迁移中间态；留在表里最大的风险是有人点一下「恢复」就与 TSP 双跑。

另含 2 条无 Hermes 源的本地任务：HFC 发布监控 10:00 / 22:00（决策点 D4）。

### 3.4 launchd（22 plist，仅列非 Apple 且与任务相关）

| 名称 | 类型 | 处置 |
|---|---|---|
| `com.tickflow.tsp` | KeepAlive 常驻 | 保留（业务主进程） |
| `ai.hermes.gateway` | KeepAlive 常驻 | 保留（cron 执行器） |
| `ai.hermes.feishu-card.sidecar` | KeepAlive 常驻 | 保留 |
| `local.dshweb` / `local.dshlanproxy` | KeepAlive 常驻 | 保留（dsh 服务） |
| `com.codebuddy.daemon` | KeepAlive 常驻 | 保留 |
| `local.bootwatch` | KeepAlive 常驻 | 保留（开机看护） |
| `com.admin.reorg-spaces` | RunAtLoad 一次性 | **移除**（已完成） |
| `com.quant.pve-clone` | RunAtLoad 一次性 | **移除**（已完成） |
| `ai.hermes.hfc.oneshot.restart` | 一次性（状态 127） | **移除** |
| `ai.hermes.gateway-{analyst,audit,coder}.disabled`、`ai.hermes.web-ui.disabled` | 已禁用 | 归档 |

## 4. 汇总：建议的最终形态

| 调度器 | 应承担 | 条数 |
|---|---|---|
| **TSP APScheduler** | 数据采集加工、交易信号、复盘、LLM 新闻报告 | 29 |
| **Hermes cron** | 元监控（失败重发、长任务看护）、系统健康巡检、skill 治理 | 4 |
| **WorkBuddy** | 需微信/会话上下文的个人办公类 | 1-2（取决 D2/D3） |
| launchd | 仅常驻服务 | 7 常驻 |
| crontab | 空 | 0 |

一句话：**TSP 管"算"，Hermes 管"看"，WorkBuddy 管"发"，launchd 管"活"。**

## 5. 需要拍板的决策点

- **D1｜21 条镜像怎么清**：TSP 已全量承接且唯一在跑。WorkBuddy 的 27 条 PAUSED + Hermes 的 30 条 disabled 是否一起软删/归档？（推荐：是，一次性清干净）
- **D2｜TradingAgents 更新检查放哪**：现在 Hermes（启用但脚本失效）与 WorkBuddy（正常）各一份。它检查的是 `~/projects/trading-agents` 仓库更新，与 TSP 数据无关。三个选项：①留 WorkBuddy 停 Hermes；②搬进 TSP `scripts/trading` 加一个 job（统一时点管理）；③Hermes 修好脚本留 Hermes。
- **D3｜A股周末交易复盘放哪**：目前只在 WorkBuddy（周六 10:00，微信推送）。它是 LLM 复盘、要读交易记录、要发微信 —— 读数据指向 TSP，发微信指向 WorkBuddy。推荐留在 WorkBuddy（微信通道是它独有），若改成发飞书则迁 TSP。
- **D4｜HFC 发布监控（10:00/22:00）**：WorkBuddy 里 PAUSED、Hermes 有 `hfc_release_watch.py`、launchd 有 oneshot plist。三处痕迹，实际无人跑。是否还要？（推荐：确认不要就三处一起清）
- **D5｜数据采集日报 18:50**：Hermes 有旧注册（disabled），TSP 无对应 job。是并入 TSP，还是确实已废弃？

## 6. 附录：取证命令

```bash
# TSP
grep -aE "trading scripts jobs registered|scheduler started" ~/projects/tsp/data/backend.log | tail -3
grep -n "add_job(" ~/projects/tsp/backend/app/jobs/daily_pipeline.py

# Hermes
python3 -c "import json,os;d=json.load(open(os.path.expanduser('~/.hermes/cron/jobs.json')));j=d.get('jobs',d);j=list(j.values()) if isinstance(j,dict) else j;print(len(j),[x['name'] for x in j if x.get('enabled')])"

# WorkBuddy
python3 -c "import sqlite3;c=sqlite3.connect(os.path.expanduser('~/.workbuddy/workbuddy.db'));print(list(c.execute('select status,name,rrule from automations where deleted_at is null')))"

# launchd
for f in ~/Library/LaunchAgents/*.plist /Library/LaunchDaemons/local.*.plist; do echo "== $f"; plutil -p "$f" | grep -E "Label|StartCalendarInterval|StartInterval|KeepAlive"; done

# crontab
crontab -l
```
