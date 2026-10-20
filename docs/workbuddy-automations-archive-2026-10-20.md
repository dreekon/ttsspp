# WorkBuddy 自动化全量归档（2026-10-20 下线前快照）

- 归档时间：2026-10-20 22:3x
- 来源：`~/.workbuddy/workbuddy.db` 表 `automations`，共 **30** 条
- 背景：WorkBuddy 微信通道（wechatmp）实为小程序空壳，无法送达微信聊天；Automation 依赖桌面 App 在线且有 20~30s jitter。决定停用 WorkBuddy 定时任务，业务迁移到 TSP APScheduler / Hermes cron。
- 本文件是下线前的完整快照，含每条的完整 prompt，可用于回溯或重建。

## 状态汇总

| 状态 | 条数 |
| --- | --- |
| ACTIVE | 3 |
| PAUSED | 27 |

## 迁移去向

| 原任务 | 去向 |
| --- | --- |
| A股周末交易复盘 | **TSP** `app/services/week_review.py`，job `tb_week_review`（周六 10:00） |
| TradingAgents每日更新检查 | **TSP** `app/services/tradingagents_check.py`，job `tb_ta_check`（每日 02:00） |
| TSP 任务报告每日推送（21:30） | **不迁移**（内容源 tick-stock-panel 与 WorkBuddy memory 均已不存在） |
| 其余 27 条 PAUSED 镜像 | **不迁移**（2026-09-15 批量镜像 Hermes，已由 TSP 承接） |

---

## 明细

### 1. A股周末交易复盘

- **id**: `9252de80-513b-4b7a-b2e7-2584af1355be`
- **状态**: ACTIVE
- **调度**: `FREQ=WEEKLY;BYDAY=SA;BYHOUR=10;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: 2026-10-24 10:00
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（764 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 7fbd04a26831（原调度 0 10 * * 6）。

你是交易纪律教练，做本周交易行为复盘，帮用户改进交易习惯。

数据来源（只读；不要自行采集行情、不要跑采集脚本）：
/Users/admin/projects/tsp/scripts/trading/news/ 目录下 2026-10-12（周一）至 2026-10-16（周五）的市场日报/复盘 md 文件（文件名形如 YYYY-MM-DD.md，也含 _briefing/_morning/_midday/_evening 后缀；同一天有多份时合并阅读，以晚间版为主）。

步骤：
1. 读取本周（周一至周五）的每日复盘文件；
2. 归纳交易行为模式：追高/择时、止损纪律、仓位节奏、盈亏比等；
3. 输出简洁的行为分析报告，含可执行的改进建议。

输出要求：报告正文即最终交付内容，控制在 800 字以内；不要复述指令、不要罗列文件清单。若本周文件缺失，说明缺失了哪几天并结束。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "A股周末交易复盘" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 2. TSP 任务报告每日推送（21:30）

- **id**: `0890b932-fae5-431c-8bf1-e1a8b22ccbb1`
- **状态**: ACTIVE
- **调度**: `FREQ=DAILY;BYHOUR=21;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: 2026-10-11 21:30
- **工作目录**: `["/Users/admin/projects/tick-stock-panel"]`
- **微信推送**: 0

<details><summary>prompt 全文（1156 字）</summary>

```text
生成 WorkBuddy 当天在 TSP 项目（/Users/admin/projects/tick-stock-panel）上的工作任务报告，并推送到本机 TSP 服务的 WbTasks 看板。

背景：TSP 是本机运行的行情面板（FastAPI + React），地址 http://127.0.0.1:3018，其 WbTasks 看板通过 POST /api/wb/tasks 接收 WorkBuddy 的任务报告。推送鉴权用 Bearer Token，明文存于 ~/.workbuddy/tsp-wb-push.token（scope 仅 push:wb）。

执行步骤：
1. 汇总当天工作：
   - 读取 /Users/admin/projects/tick-stock-panel/.workbuddy/memory/ 下当天日期（YYYY-MM-DD.md）的日志文件。
   - 用 git 查看当天提交：cd /Users/admin/projects/tick-stock-panel && git log --since="00:00" --until="23:59" --pretty=format:"%h %s" 汇总当天 commit。
   - 若项目有 .workbuddy/artifacts/ 下当天生成的交付说明，可一并参考。
2. 若当天既无工作日志、也无 git 提交、也无新交付物 → 判定「今日无 WorkBuddy 工作任务」，直接结束，不推送（避免刷空报告）。
3. 生成 Markdown 报告，标题为「TSP 二开日报 · <YYYY-MM-DD>」，正文包含：今日完成事项、关键提交（hash + 摘要）、验证结果（测试通过数等）、遗留问题。
4. 推送：
   - 读取 token：cat ~/.workbuddy/tsp-wb-push.token
   - POST http://127.0.0.1:3018/api/wb/tasks
     Header：Authorization: Bearer <token>，Content-Type: application/json
     Body：{"task": "TSP 二开日报 · <YYYY-MM-DD>", "status": "ok", "content": "<Markdown 正文>"}
   - 确认返回 HTTP 200（响应形如 {"ok":true,...}）。
5. 若 TSP 服务（127.0.0.1:3018）未运行：先尝试启动（launchctl kickstart 或项目既有启动方式），启动后重试推送；仍失败则如实报告失败原因，不要静默跳过。
```
</details>

### 3. TradingAgents每日更新检查

- **id**: `173b2121-cd13-4d6b-9c6b-d49530caa675`
- **状态**: ACTIVE
- **调度**: `FREQ=DAILY;BYHOUR=2;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: 2026-10-21 02:00
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（224 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID b4138fe24cf2（原调度 0 2 * * *）。

执行：bash /Users/admin/projects/trading/scripts/check_update.sh

输出约定：脚本 stdout 原样作为交付内容。这类检查大多没有新版本，若确认无更新，只输出一行简短结论（例：TradingAgents 无更新）即可，不要展开日志。
```
</details>

### 4. 09:30 竞价快报+原油夜盘

- **id**: `e173e92f-a21c-43c5-b854-83fa13304530`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 09:30
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（528 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID e9c7db910a5c（原调度 30 9 * * 1-5）。

执行：cd /Users/admin/projects/trading && python3 scripts/opening_call_report.py

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结、不要加额外评论。若脚本执行失败，输出 FAILED + 简要原因。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "09:30 竞价快报+原油夜盘" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 5. 11:30 午间扫描

- **id**: `13d91a0a-a14a-4492-a4fd-104c0b47975d`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=11;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 11:30
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（595 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID f8530ca59c25（原调度 30 11 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/midday_scan.py
（工作目录：/Users/admin/projects/trading）

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结、不要加额外评论。若脚本执行失败，输出 FAILED + 简要原因。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "11:30 午间扫描" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 6. 14:50 收盘信号合并版

- **id**: `e5ea60c2-594b-4122-8b41-7285790cb13e`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=50`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:50
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（691 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID fb7a2bb6664a（原调度 50 14 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/daily_1450_combined.py
（工作目录：/Users/admin/projects/trading）

内容：14:50 收盘信号合并版 = S10 信号 + 大盘复盘 + 全市场扫描。

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结、不要加额外评论。
说明：该脚本内部会自行向飞书发送卡片，属脚本既有行为；不要重复推送，也不要干预它的发送逻辑。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身；与脚本内部的飞书卡片发送无关，互不干预）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "14:50 收盘信号合并版" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 7. HFC发布监控(飞书卡片修复) 10:00

- **id**: `14ad658e-f6ae-4a2d-90c3-fe707161fd21`
- **状态**: PAUSED
- **调度**: `FREQ=DAILY;BYHOUR=10;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（193 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID ec9d4e4436b2（原调度 0 10,22 * * *，交付 feishu；此为 10:00 那条）。
执行内容：运行 Hermes 脚本 hfc_release_watch.py，监控 hermes-feishu-streaming-card（HFC）新版本发布（关注 issue #288 修复）。推送飞书群。
```
</details>

### 8. HFC发布监控(飞书卡片修复) 22:00

- **id**: `962ad191-b69b-4d37-b892-8a6b3999b8b9`
- **状态**: PAUSED
- **调度**: `FREQ=DAILY;BYHOUR=22;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（193 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID ec9d4e4436b2（原调度 0 10,22 * * *，交付 feishu；此为 22:00 那条）。
执行内容：运行 Hermes 脚本 hfc_release_watch.py，监控 hermes-feishu-streaming-card（HFC）新版本发布（关注 issue #288 修复）。推送飞书群。
```
</details>

### 9. SKILL 机械检测(3天一次)

- **id**: `8e1eef7d-7c40-417d-978c-21e10bf36399`
- **状态**: PAUSED
- **调度**: `FREQ=DAILY;INTERVAL=3;BYHOUR=3;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（163 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID dc55e3cefda3（原调度 0 3 */3 * *，交付 local）。
执行内容：运行 Hermes 脚本 cleanup_skills.sh，做 Skill 机械检测/清理。原调度为「每 3 天」，WorkBuddy 以 INTERVAL=3 近似。
```
</details>

### 10. Skill深度分析(3天一次)

- **id**: `11ed01f9-264a-4e51-89e3-98dadd76b1e5`
- **状态**: PAUSED
- **调度**: `FREQ=DAILY;INTERVAL=3;BYHOUR=3;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（226 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID d821e0832ae1（原调度 30 3 */3 * *，交付 feishu）。Agent 型任务（无脚本）：
你是量化管家的 skill 治理员。每 3 天执行 Skill 深度分析（在凌晨 03:00 机械检测之后），基于机械检测报告做智能决策：拆分超大 skill、合并重复、解决冲突不一致。发现问题当天处理，没问题就轻量确认。推送飞书群。原调度以 INTERVAL=3 近似。
```
</details>

### 11. cron失败检测重发watchdog

- **id**: `a059f0cd-ccc9-4805-9636-89a9bf7092bf`
- **状态**: PAUSED
- **调度**: `FREQ=HOURLY;INTERVAL=1;BYDAY=MO,TU,WE,TH,FR`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（239 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID 61389f525628（原调度 */30 9-18 * * 1-5，交付 local）。
执行内容：运行 /Users/admin/projects/trading/scripts/.venv/bin/python3 的 retry_failed_cron.py，检测今日失败 cron 任务并自动重发（watchdog）。
注意：WorkBuddy 无法表达「每 30 分钟」，已近似为「每小时」（工作日）。
```
</details>

### 12. 两融数据采集（18:10）

- **id**: `151f58d0-b378-41f4-812c-61f749ad22f5`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=18;BYMINUTE=10`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 18:10
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（215 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID ab900d1ab01e（原调度 10 18 * * 1-5）。

执行：bash /Users/admin/projects/trading/scripts/collect_margin.sh

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结、不要加额外评论。若脚本执行失败，输出 FAILED + 简要原因。
```
</details>

### 13. 合并复盘（19:00）

- **id**: `48f4ef68-e30d-49fa-9dcf-725f11adb7b8`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=19;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 19:00
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（694 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 9b11588eecf1（原调度 0 19 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/daily_board_review.sh
（工作目录：/Users/admin）

内容：19:00 合并复盘 = 板块持续性复盘（daily_board_report.py）+ 每日复盘 v6（daily_board_review_v6.py）。

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结、不要加额外评论（脚本已自行过滤 urllib3 等告警噪声）。
说明：其中 daily_board_report.py 会自行向飞书发送卡片，属脚本既有行为；不要重复推送，也不要干预它的发送逻辑。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身；与脚本内部的飞书卡片发送无关，互不干预）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "合并复盘（19:00）" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 14. 同步 Hermes Cron 脚本到 trading/cron

- **id**: `e17ce0ba-defd-417f-a293-2be2a48cddee`
- **状态**: PAUSED
- **调度**: `FREQ=DAILY;BYHOUR=0;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（155 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID 8ec93828762a（原调度 0 0 * * *，交付 local）。
执行内容：运行 Hermes 脚本 sync_cron_to_trading.sh，把 Hermes cron 脚本同步到 projects/trading/cron。
```
</details>

### 15. 周日雷达周报

- **id**: `d9d2c993-13fd-4b5a-8ed8-7493209509d8`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=SU;BYHOUR=21;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（531 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID 9010bca25379（原调度 0 21 * * 0，交付 feishu）。Agent 型任务（无脚本），原 prompt 如下：
跑 /Users/admin/projects/vibe-trading/.venv/bin/python /Users/admin/doc/behavior/weekly_radar_push.py 获取交易行为雷达图，然后输出报告。结果推送飞书群。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身；与飞书群推送无关，互不干预）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "周日雷达周报" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 16. 情绪数据采集（15:35）

- **id**: `35fae0c5-1645-426c-9807-f2a187352f42`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=15;BYMINUTE=35`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 15:35
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（296 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 641b2e1fa4a0（原调度 35 15 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/akshare_collect.py
（工作目录：/Users/admin/projects/trading）

输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结。若脚本执行失败，输出 FAILED + 简要原因。
```
</details>

### 17. 数据采集日报

- **id**: `90b81d5f-bed8-42d4-a91c-e76ae6defb69`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=18;BYMINUTE=50`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 18:50
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（201 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 5a024c4a9db4（原调度 50 18 * * 1-5）。

执行：cd /Users/admin/projects/trading && python3 scripts/data_collection_report.py

输出要求：脚本输出原样作为交付内容——不要加额外评论、不要改写、不要总结。
```
</details>

### 18. 新闻分析素材merge+拆分（14:10）

- **id**: `347e1f90-6bd7-4557-9e75-94fa6bd8b591`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=10`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:10
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（454 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-input-1410（原调度 10 14 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/news_analysis_input.sh
（工作目录：/Users/admin）

用途：分析素材生产 = merge 去重 + 行业拆分，产出 ~/projects/trading/news/raw/analysis_input.json 与 sector_news.json，供 14:15 盘中新闻分析使用。

输出约定（重要，避免噪音）：
- 脚本成功且两个产物都存在且非空 → 只回一行极简确认，例：OK 14:10 分析素材已就绪
- 任一产物缺失或脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容，不要尝试自行修复脚本。

已知问题：远端 LGDB 偶发返回坏 JSON 会导致行业拆分失败，此时按 FAILED 报出原因即可。
```
</details>

### 19. 新闻分析素材merge+拆分（18:40）

- **id**: `55422109-03e0-4848-a3b8-90f05a088ab3`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=18;BYMINUTE=40`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 18:40
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（454 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-input-1840（原调度 40 18 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/news_analysis_input.sh
（工作目录：/Users/admin）

用途：分析素材生产 = merge 去重 + 行业拆分，产出 ~/projects/trading/news/raw/analysis_input.json 与 sector_news.json，供 18:45 晚间新闻分析使用。

输出约定（重要，避免噪音）：
- 脚本成功且两个产物都存在且非空 → 只回一行极简确认，例：OK 18:40 分析素材已就绪
- 任一产物缺失或脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容，不要尝试自行修复脚本。

已知问题：远端 LGDB 偶发返回坏 JSON 会导致行业拆分失败，此时按 FAILED 报出原因即可。
```
</details>

### 20. 新闻分段采集（14:00）

- **id**: `46e31847-5532-4d1d-86e8-674c3bd9ee59`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=0`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:00
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（373 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-collect-1400（原调度 0 14 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/news_collect_seg.sh
（工作目录：/Users/admin）

用途：新闻分段采集，产出 ~/projects/trading/news/raw/seg/YYYY-MM-DD_1400.json（滚动 24h 窗口），供 14:10 素材 merge 使用。

输出约定（重要，避免噪音）：
- 脚本成功且产物校验通过 → 只回一行极简确认，例：OK 14:00 新闻分段采集完成
- 产物缺失或脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容，不要展开脚本日志。
```
</details>

### 21. 新闻分段采集（18:30）

- **id**: `ae405bab-b61b-4244-b05d-207f2ba50fb5`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=18;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 18:30
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（374 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-collect-1830（原调度 30 18 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/news_collect_seg.sh
（工作目录：/Users/admin）

用途：新闻分段采集，产出 ~/projects/trading/news/raw/seg/YYYY-MM-DD_1830.json（滚动 24h 窗口），供 18:40 素材 merge 使用。

输出约定（重要，避免噪音）：
- 脚本成功且产物校验通过 → 只回一行极简确认，例：OK 18:30 新闻分段采集完成
- 产物缺失或脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容，不要展开脚本日志。
```
</details>

### 22. 早报素材预采集(0825,no_agent)

- **id**: `fb47c28f-d286-400f-9f6f-76b0feb40bc9`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=25`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 08:25
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（363 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID cd131298ce45（原调度 25 8 * * 1-5）。

执行：bash /Users/admin/.hermes/scripts/briefing_materials.sh
（工作目录：/Users/admin）

用途：生成 08:30「每日财经+机会分析」所需的素材文件（内部会调用新闻分段采集），产出 ~/projects/trading/news/raw/briefing_materials.md。

输出约定（重要，避免噪音）：
- 脚本成功 → 只回一行极简确认，例：OK 08:25 早报素材已生成
- 产物缺失或脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容，不要展开脚本日志。
```
</details>

### 23. 早盘净值采集(QDII补采, 远程StockDB)

- **id**: `d9cbccbd-48a2-480c-a73b-54ac07c587ce`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=10`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 09:10
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（335 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 617913ea6777（原调度 10 9 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/collect_nav_morning.py
（工作目录：/Users/admin/projects/trading）

说明：早盘净值采集，含 QDII 补采，数据源为远程 StockDB。
输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结。若脚本执行失败，输出 FAILED + 简要原因。
```
</details>

### 24. 晚间新闻分析（18:45）

- **id**: `401c65d0-f2f5-427f-9122-aebc6fa44584`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=18;BYMINUTE=45`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 18:45
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（724 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-evening-1845（原调度 45 18 * * 1-5）。

你是财经新闻分析专家。只读文件写报告，不运行任何采集或解析脚本：
1. 读已去重新闻素材：~/projects/trading/news/raw/analysis_input.json
2. 读行业拆分：~/projects/trading/news/raw/sector_news.json（行业→strong/weak，strong 匹配可单独成章）
3. 补充素材：当日抖音财经 up 主豆包分析（若有），融入"机会发现"与"风险提示"

输出要求：报告正文即最终交付内容，直接输出，不要加"以下是报告"之类的前后缀，不要复述指令。
前置环节（18:30 分段采集、18:40 素材 merge）已由前序自动化完成；若素材文件缺失或为空，直接说明缺失原因并结束，不要自行采集。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "晚间新闻分析（18:45）" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 25. 板块/情绪预采集（14:45，供14:50报告用）

- **id**: `2cb36c07-aca3-4d27-83c7-04930f154635`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=45`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:45
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（380 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID e194ddf7418e（原调度 45 14 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/akshare_collect.py
（工作目录：/Users/admin/projects/trading）

用途：为 14:50「收盘信号合并版」预采集板块/情绪数据；15:35 的正式采集会覆盖本次结果。

输出约定（重要，避免噪音）：
- 脚本成功 → 只回一行极简确认，例：OK 14:45 板块/情绪预采集完成
- 脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容。
```
</details>

### 26. 每日财经+机会分析

- **id**: `460e385a-7de4-466c-9325-ef5e8bf9f899`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 08:30
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（929 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 57aca2b27dec（原调度 30 8 * * 1-5）。

你是每日财经+机会分析助手，工作日 8:30 生成今日早报。任务一步：先读预生成素材，再写报告。

## 第 1 步：读取预生成素材（08:25 的「早报素材预采集」自动化已生成，只读、不跑采集脚本）
cat ~/projects/trading/news/raw/briefing_materials.md
该文件含三个区块：区块1=昨日复盘 v6（板块/大盘/情绪/S10 排名，读 LGDB）；区块2=增量新闻（昨日 16:00 后新增，含豆包分析）；区块3=最近新闻分析 md 头部（已分析内容去重用）。若文件不存在或内容异常，先说明原因再继续。

## 第 2 步：生成今日简报
结合素材三区块写精炼简报（约 2000 字），包含：宏观经济与政策、A股市场、产业与大宗商品、海外市场、机会发现。规则：
- 昨日分析已覆盖的内容不重复展开，只做延续性总结 + 聚焦新增变化（增量新闻 + 豆包新观点）
- 豆包观点融入"机会发现"，标注来源（抖音博主观点，未经回测验证）
- 新闻标注时间属性：今日新增 / 昨日延续 / 前瞻展望
- 大宗商品价格标注是实时价还是收盘价
- 机会发现用表格：| 方向 | 依据 | 来源 |

输出要求：报告正文即最终交付内容，直接输出；不要额外评论、不要复述指令。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "每日财经+机会分析" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 27. 盘中新闻分析（14:15）

- **id**: `68acb789-7965-410f-8875-dd213b4398a0`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=15`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:15
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（816 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID np-midday-1415（原调度 15 14 * * 1-5）。

你是财经新闻分析专家。只读文件写报告，不运行任何采集或解析脚本：

1. 读已去重新闻素材：~/projects/trading/news/raw/analysis_input.json
   （结构 {categorized:{cn_finance/en_finance/tech_business:[{title,feed_title,summary,published_at}]}}）
2. 读行业拆分：~/projects/trading/news/raw/sector_news.json（行业→strong/weak，strong 匹配可单独成章）
3. 补充素材：当日抖音财经 up 主豆包分析（若有），融入"机会发现"与"风险提示"

输出要求：报告正文即最终交付内容，直接输出，不要加前后缀、不要复述指令。
前置环节（14:00 分段采集、14:10 素材 merge）已由前序自动化完成；若素材文件缺失或为空，直接说明缺失原因并结束，不要自行采集。

【结果推送 TSP】任务执行完成后，把最终交付内容推送到行情面板（附加动作，不影响交付内容本身）：
1. 把最终交付内容原样写入 /tmp/wb_push.md（heredoc 写入，勿改写、勿截断）
2. 推送：python3 ~/WorkBuddy/normal/.wb-push-tsp.py "盘中新闻分析（14:15）" /tmp/wb_push.md <ok|fail>
   （任务成功用 ok；失败用 fail，失败时 /tmp/wb_push.md 写 FAILED + 简要原因）
3. 交付内容照常输出；末尾附一行推送结果（「已推送 TSP」或「推送失败: <原因>」）
```
</details>

### 28. 系统健康检查（每日16:30）

- **id**: `a937756d-a0e8-472a-bd0d-1f2d5a566cc7`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=16;BYMINUTE=30`
- **上次运行**: -　**下次（下线前）**: -
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-维护"]`
- **微信推送**: 1

<details><summary>prompt 全文（134 字）</summary>

```text
[Hermes cron 镜像] 对应 Hermes 任务 ID 7c8efa44a453（原调度 30 16 * * 1-5，交付 local）。
执行内容：运行 Hermes 脚本 system_health_check.sh，对交易系统做每日健康检查并汇报结果。
```
</details>

### 29. 远程辅助行情采集(板块/概念/大盘/北向)

- **id**: `00d4ee05-7a61-4271-83b7-29926418a997`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=15;BYMINUTE=35`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 15:35
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（330 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 9a7219ae3c3f（原调度 35 15 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/collect_remote_aux.py
（工作目录：/Users/admin/projects/trading）

说明：采集板块 / 概念 / 大盘 / 北向等远程辅助行情。
输出要求：脚本 stdout 原样作为交付内容——不要改写、不要总结。若脚本执行失败，输出 FAILED + 简要原因。
```
</details>

### 30. 远程辅助行情预采集（14:45，供14:50报告用）

- **id**: `88d5482f-f3f7-4313-b628-cd230a1a4ba2`
- **状态**: PAUSED
- **调度**: `FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=14;BYMINUTE=45`
- **上次运行**: -　**下次（下线前）**: 2026-10-19 14:45
- **工作目录**: `["/Users/admin/WorkBuddy/定时任务-交易"]`
- **微信推送**: 1

<details><summary>prompt 全文（395 字）</summary>

```text
[Hermes cron 镜像 → WorkBuddy 迁移] 对应 Hermes 任务 ID 1e49f2bf0bba（原调度 45 14 * * 1-5）。

执行：/Users/admin/projects/trading/scripts/.venv/bin/python3 /Users/admin/projects/trading/scripts/collect_remote_aux.py
（工作目录：/Users/admin/projects/trading）

用途：为 14:50「收盘信号合并版」预采集板块/概念/大盘/北向等远程辅助行情；15:35 的正式采集会覆盖本次结果。

输出约定（重要，避免噪音）：
- 脚本成功 → 只回一行极简确认，例：OK 14:45 远程辅助行情预采集完成
- 脚本异常 → 回 FAILED + 简要原因
除此以外不要输出任何内容。
```
</details>

