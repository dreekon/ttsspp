# DSH 定时任务迁移（Hermes cron → DSH 原生 schedule）

> 状态：**已完成**（2026-11-01）。8 个任务全部迁到 DSH，Hermes 侧对应 job 已全部 pause（可恢复）。
> 事实源：`scripts/ops/dsh_schedule_tasks.json`（机器可读清单）｜`scripts/ops/dsh_schedule_migrate.py`（实施脚本）。

## 一、为什么迁

用户主要用 **dsh-web**。Hermes 的 `no_agent` 模式虽然省 token，但它的脚本执行与投递链路
在 Hermes 进程内，跨进程运维监控价值有限；DSH 的 `dsh-schedule` 是**宿主级持久提醒**：
到点给绑定 Session 注入 follow-up 唤醒 agent，宿主重启后仍在，UI 上可见可管理。

**代价**：DSH 每次唤醒都会跑一次完整 agent turn（≈5 万 token 上下文），比 Hermes
`no_agent` 的纯脚本执行贵一个数量级。8 个任务里只有「长任务进度看护」是高频（*/5），
其余 7 个都是每天或每 3 天一次，总量可接受。

## 二、迁移结果

| # | 任务 | 类型 | cron (Asia/Shanghai) | Hermes job | Hermes 现状 |
|---|---|---|---|---|---|
| 1 | TSP-系统健康检查 | script | `30 16 * * 1-5` | `7c8efa44a453` | paused |
| 2 | TSP-SKILL机械检测 | script | `0 3 */3 * *` | `dc55e3cefda3` | paused |
| 3 | TSP-周日雷达周报 | agent | `0 21 * * 0` | `9010bca25379` | paused |
| 4 | TSP-Skill深度分析 | agent | `30 3 */3 * *` | `d821e0832ae1` | paused |
| ~~5~~ | ~~TSP-长任务进度看护~~ | script | ~~`*/5 8-23 * * *`~~ | `6b2b23bccf68` | **已删除** |
| 6 | TSP-记忆Skill过期审计 | script | `20 4 */3 * *` | `6c18e9c72d47` | paused |
| 7 | TSP-记忆Skill语义复核 | agent | `10 7 */3 * *` | `a7f60a3b2551` | paused |
| 8 | TSP-日志轮转 | script | `10 6 * * *` | `e3a5353b069b` | paused |

> **2026-11-01 收尾**：#5「TSP-长任务进度看护」已删除——其监控对象
> （`/Users/admin/projects/trading`、`tick-stock-panel`）已不存在，且是唯一高频任务
> （`*/5` 192 次/天 ≈ 10 万 token/天）。现余 7 个任务。

DSH 侧 Session：`tsp-ops-session-a`（标题「TSP 运维定时任务-A」，cwd `/Users/admin`，
权限 `danger-full-access`）。

## 三、关键机理（踩过的坑）

### 1. 建 Session 三步法
`session/create` **没有** `permissionPreset` 参数；权限只能走 slash command：

1. `session/create`，`cwd=/Users/admin`（**必须**，见下）、`agentPreset=standard`
2. `commands/execute` 发 `/permission danger-full-access`
   - wire 字段是 **`agentId`**（不是 `agent`）
   - 用 `session/prompt` 发这串**不会执行命令**
3. `session/projections` 断言 `permissions.currentValue == "danger-full-access"`

### 2. 沙箱可写根 = Session 的 cwd
`workspaceRoot: process.cwd()` 只是无 session 兜底。要写 `~/.hermes/**`，
Session 必须建在 `/Users/admin`。

### 3. 审批死锁是静默的
`approval: ask` 仅在「沙箱拒绝 → 模型申请 `sandbox_permissions` 升级」时触发，
一旦触发 turn **永久悬挂**（实测 >180s，steps/llmMs 冻结，**不报错**）。
无人值守任务必须 `danger-full-access`，且 prompt 里禁止升级请求。

### 4. bash 超时语义
`timeoutMs: 60000` 是**默认值不是硬上限**（`clampTimeout=min(requested??def,max)`，
max=600000）；`run_in_background: true` **无超时**。长脚本须
`job_output(wait:true, timeout_ms≤600000)` 轮询。

### 5. cron 表达式
DSH 为 5 字段 Vixie。Hermes 的 8 个表达式（含 `*/3`、`*/5`）经 DSH 规范化后
**逐字节相同**，无需改写。时区必须显式 `Asia/Shanghai`。

### 6. RPC 形状
body 是 typert 风格 `{"type":"client-request","rpcId":..,"method":..,"payload":{"args":{..}}}`，
业务结果在 `result.value`。认证：`GET /connect?token=<TOKEN>&interactions=answer` 换 cookie
（`?token=` 直打 `/api` 是 401，Bearer 也是 401）。

### 7. `schedule_create` 没有 Remote RPC
它是 **agent 工具**，且总是绑定到调用它的 Session。所以建任务必须**通过 agent 驱动**
（发一条 instruct 让 agent 调 `schedule_create`），一次一个任务。

**但改 prompt 有捷径**：`schedule/update` 是 Remote RPC，做 compare-and-set
（`expected` 传完整观测记录），**不消耗 agent turn**。

### 8. `hermes send` 没有 `--text`
正文是**位置参数**：

```bash
hermes send --to wecom:<chat_id> "消息正文"     # 对
hermes send --to wecom:<chat_id> --text "..."    # 错：unrecognized arguments: --text (exit 2)
```

### 9. DSH 侧模型清理（未做）
`~/.dsh/profiles/web/cordis.patch.yml` 的 `modelSelectionCn.enabledModelIds`
仍含 `deepseek-v4.1-flash`（对应已被吊销的 Hermes 账号）。需摘掉并重启 DSH web。

## 四、脚本用法

```bash
python3 scripts/ops/dsh_schedule_migrate.py backup            # 备份 DSH store + 记录 Hermes 状态
python3 scripts/ops/dsh_schedule_migrate.py session           # 建/复用 Session + 切权限
python3 scripts/ops/dsh_schedule_migrate.py migrate           # 建 8 行（走 agent，按标题幂等）
python3 scripts/ops/dsh_schedule_migrate.py fix-prompts       # 用当前模板重写 8 行 prompt（CAS，不耗 turn）
python3 scripts/ops/dsh_schedule_migrate.py cleanup-test-rows # 删掉 8 行以外的 TSP 残留行
python3 scripts/ops/dsh_schedule_migrate.py verify            # 逐行核对 title/cron/tz/kind/prompt
python3 scripts/ops/dsh_schedule_migrate.py pause-hermes      # 停用 Hermes 侧 8 个
python3 scripts/ops/dsh_schedule_migrate.py status            # 双侧状态总览
python3 scripts/ops/dsh_schedule_migrate.py delete-task --title "标题"   # 删单行
```

`migrate` 靠**标题**匹配已有行，重复执行不会重复建。

## 五、实测验证记录（2026-11-01）

| 验证项 | 结果 |
|---|---|
| Session 权限 | `permissions.currentValue == "danger-full-access"` ✓ |
| Session cwd | `/Users/admin` ✓ |
| 8 行 spec 核对 | `verify` → **8/8 rows match the spec** ✓ |
| 投递链路 | 3 次 schedule 投递（seq 131/159/188）→ agent 收到 `[SCHEDULE REMINDER]` → 跑 bash → `job/settled` ✓ |
| wecom 推送 | 实际发出，`hermes send` 返回 `sent` ✓ |
| 脚本执行 | `longtask_watchdog.sh` 由 DSH agent 在 `/Users/admin` cwd 下执行，返回 `(no output)`（无产出不推送，符合预期）✓ |
| Hermes 侧 | 8 个 job 全部 `paused` ✓ |

## 六、回滚

```bash
hermes cron resume 7c8efa44a453      # 逐个恢复（pause 是可恢复的，不是删除）
python3 scripts/ops/dsh_schedule_migrate.py delete-task --title "TSP-系统健康检查"   # 删单行
```

DSH 侧删行后若要重建，重跑 `session` + `migrate`。

## 七、遗留

- **watchdog 已删除**（2026-11-01）：原 `*/5 8-23 * * *` 高频任务，监控对象已失效，直接删除而非降频。
- **DSH 模型清理（已核实，无需改）**：任务运行时模型继承 Session `tsp-ops-session-a` 的
  `modelSelection.next = xdpool/minimax-m3.1-flash`（实测创建 schedule 的 agent 动作即用此模型）。
  `deepseek-v4.1-flash` 仅残留在磁盘缓存 `tsp-ops-session-a.json` 的 `subagentModelSelectionPolicy`
  字段（DSH 运行时 projections 已不读取该字段），无需清理。dsh-web 前台模型由用户自行在 UI 设置。
- **Hermes gateway**：`Service definition is stale relative to the current Hermes install`
  警告仍在（`hermes pm repair` 已修复 CLI，但 plist 与 install 仍不同步），
  建议择时跑 `hermes gateway start`（会重启 gateway）。
- **NAS 读服务依赖已修复**（2026-11-01）：`stockdb.service` 原 `Requires=mount_data.service`
  被 fnOS virtiofs 数据池挂载失败（`mount_data.service` failed）连带拖垮，导致读服务
  inactive、TSP 全链路读不到 LGDB。已移除该强依赖（stockdb 数据在 `appdata/stockdb`，
  不依赖 `/vol1/1000/data` virtiofs 挂载），读服务恢复 `active`+`enabled` 开机自启。
