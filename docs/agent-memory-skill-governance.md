# Agent 记忆与技能治理规范

> 目的：解决两个反复出现的问题 —— **记忆老旧失效**（写进去的端口/路径/数量后来不成立，文本不会自己变）
> 和 **前后不一致**（同一事实在多份记忆/技能里各写一遍，改一处漏一处）。
> 建立日期：2026-10-20。规则源：`docs/agent-facts.yaml`。检查器：`scripts/ops/memory_audit.py`。

---

## 一、根治手段：按「易变性」分层，而不是靠人记得改

| 层 | 载体 | 放什么 | 维护者 | 一致性要求 |
|---|---|---|---|---|
| **L0 事实层** | `docs/agent-facts.yaml`（git 版本化） | 端口、地址、数量、路径、运行状态 —— **带探针可自动验活** | 各事实的 owner | 唯一真源，机器可验 |
| **L1 长期记忆** | 各 agent 的 `.workbuddy/memory/MEMORY.md` 等 | 为什么这样做、踩过什么坑、操作红线 | 该 agent 自己 | 允许分叉，但**只准放低挥发性内容** |
| **L2 工作日志** | `memory/YYYY-MM-DD.md` | 当日做了什么、决策与证据 | 该 agent 自己 | 不要求一致，30 天归档 |

**唯一硬规则：易变事实不许写进 L1，只许引用 L0 的 key。**

理由：分叉本身不可怕，可怕的是分叉的是会变的东西。坑和经验（"为什么 15:30 会误判"）十年不变，
复制一百份也没事；而"当前有 23 个 job""地址是 8888"这种，一周就能变。
把易变的挪进一个带探针的文件，分叉就从"必然发生"降级为"不可能发生"。

---

## 二、各 agent 的边界（谁的地盘）

| agent | 记忆权威域 | 技能归属 | 边界 |
|---|---|---|---|
| **TSP** | 业务事实、代码约定、数据源、调度时点 | 无（业务逻辑在代码里，不靠 skill） | 不写其他 agent 的运维细节 |
| **Hermes** | 跨进程运维、调度治理、hermes 自身配置 | `~/.hermes/skills`（70 项，唯一 owner） | 不写 TSP 业务细节，只写怎么观测它 |
| **WorkBuddy** | 个人办公、会话上下文；**定时任务已于 2026-10-20 全部下线** | 经软链共用 `~/data/projects/_shared/skills`（7 项） | 不再承担定时任务 |
| **dsh** | 用户偏好、跨项目习惯 | 无 | 不放项目事实 |

跨域信息一律**引用**不**复制**：Hermes 要知道 TSP 的几个 job，引用 `tsp.scheduler.job_count`，
不抄一个数字进自己的记忆。

---

## 三、技能治理：复用已有机制，不另起炉灶

2026-10-20 核查确认，**Hermes 侧本来就有 skill 优化任务**（每 3 天一轮），本次不重建，
只补齐它没有覆盖的维度：

| 维度 | 由谁做 | 频率 | 现状 |
|---|---|---|---|
| **体积 / 结构**（token 瘦身、超大 skill 拆分、去重） | Hermes cron `SKILL 机械检测(3天一次)` → `cleanup_skills.sh` → `cleanup_skills.py` | 每 3 天 03:00 | 机制在跑，但 **10-19 那次 error：`Script timed out after 3600s`**（现在手工跑 <90s 正常，疑似与 03:30 的深度分析抢 git 锁）|
| **语义治理**（拆分决策、合并重复、解决冲突） | Hermes cron `Skill深度分析(3天一次)` → LLM | 每 3 天 03:30 | 机制在跑，但 prompt 里引用的 `/Users/admin/projects/trading/scripts/.venv/bin/python3` **已随 trading 目录删除** → 第一步必失败 |
| **有效性 / 一致性**（失效路径、陈旧引用、跨 agent 事实漂移） | TSP `tb_memory_audit` → `scripts/ops/memory_audit.py` | 每周一 07:30 | **2026-10-20 新增** |

三者分工明确，禁止重叠：
- 体积瘦身只在 Hermes 侧做 —— TSP 不碰 skill 文本；
- 语义改写只在 Hermes 侧做 —— 跨 agent 改别人 skill 是治理事故；
- 有效性/一致性由 TSP 做 —— 它只读，从不修改，报告推 wb_tasks 看板。

---

## 四、检查器做什么（`scripts/ops/memory_audit.py`）

只读，绝不修改任何文件。四类检查：

1. **事实探活** —— 逐个 probe L0：HTTP / TCP / 路径存在 / launchd 状态 / 命令实测值；
2. **记忆陈旧** —— 用 `stale_markers` 扫各 agent 的 MEMORY.md，命中即 FAIL（含「警示语境」豁免，
   讲历史坑不算陈旧）；
3. **技能失效** —— 扫技能目录里的失效引用 + 引用了不存在的绝对路径；
4. **跨 agent 一致性** —— 检出记忆里重复复写易变事实且取值与 L0 不符的情况。

```bash
cd ~/projects/tsp
./backend/.venv/bin/python scripts/ops/memory_audit.py            # 全量
./backend/.venv/bin/python scripts/ops/memory_audit.py --only hermes
./backend/.venv/bin/python scripts/ops/memory_audit.py --json     # 机器可读
```

退出码 0=全通过 / 1=有 FAIL。报告同时落 `scripts/trading/logs/memory_audit_<date>.log`。

---

## 五、硬性规则（五条）

1. **易变事实只写 `docs/agent-facts.yaml`**，记忆里写 key 不写值。改了值必须顺手改 `verified_at`。
2. **每台机器的 MEMORY.md 上限 8 KB**，超限先删过期条目（超了会被注入时截断，等于部分记忆直接失效）。
3. **迁移、改路径、改端口之后必须跑一次体检**，不看报告不算完。
4. **技能只由 owner agent 修改**，其他 agent 只读；跨域改是事故。
5. **动 skills 目录（尤其改软链）后要确认目标真实存在** —— WorkBuddy 曾因 `~/.workbuddy/skills`
   软链悬空导致启动管线 ENOENT、调度器静默不启动（界面正常、只有自动化全停，极难从表象发现）。

---

## 六、当前基线（2026-10-20 首跑）

18 项检查，**FAIL 2 项，均为历史技能残留，等 owner 处理**：

| 位置 | 问题 | 处理建议 |
|---|---|---|
| `~/.hermes/skills` 5 个技能 | `trading` 120 处、`financial` 3、`mandatory-audit-workflow` 1、`swarm-checklist-template` 1、`workflow` 1 指向已删的 `projects/trading` / `/vol1` | 由 Hermes 侧批量改指向 `tsp/scripts/trading`；`trading` 体量大，建议先修高频引用的路径表 |
| `~/data/projects/_shared/skills` 3 个技能 | `tick-stock-panel-dev` 14、`nas-hosted-project-upgrade` 6、`gitea-mirror-backup` 1 全是 NAS 时代路径 | 前两个是 TSP 二开/升级技能，路径已全错，建议改名为 `tsp-*` 并重写路径 |
| `~/.hermes/skills` 18 个技能 | 引用了不存在的绝对路径（WARN，多为历史产物路径） | 低优先，随下次瘦身一起清理 |

TSP 自身已归零：MEMORY.md 19.6 KB → 4.9 KB，陈旧引用 0，事实探活 11/11 通过。

---

## 七、用户级记忆跨端体检（2026-10-23 新增）

### 7.1 问题：用户级记忆存在两份，互不共享

| 文件 | 读者 | 体积（2026-10-23） |
|---|---|---|
| `~/.deepseek-harness/MEMORY.md` | dsh-memory-palace → 注入给 DSH agent | 1388 B / 6 条 |
| `~/.workbuddy/MEMORY.md` | WorkBuddy 桌面版 | 4682 B / 21 条 |

插件设计上把两者**刻意解耦**（`lib/index.js` 注释：「与 WorkBuddy 的 .workbuddy 解耦」）：
`buddyWorkspaceMemoryDirs` 只桥接**项目级**目录（`.workbuddy/memory`），**用户级只认
`userMemoryPath` 单值**。后果是写在 A 里的偏好，B 侧 agent 看不到。

实测两份**零重复、完全互补**：DSH 6 条讲「怎么做事」，WB 15 条讲「环境与偏好」。
其中「少用图表/语气正式/小鹤双拼/本机硬件」只在 WB 侧 → agent 输出形式长期靠猜，
每次新会话都要用户重申，这正是「反复强调环境」痛点的根因之一。

### 7.2 检查器：`scripts/ops/memory_sync.py`（只读）

与 `memory_audit.py` 同一红线：**绝不修改任何记忆文件**，修复动作留给人或上层 agent。

四类检查：

1. **主题覆盖矩阵** —— 10 个主题 × 2 份文件，标出「仅某侧」的缺口；
2. **体积** —— DSH 侧超 `userBudgetChars`（默认 8000B）即 FAIL，因为超出部分会被
   「E 投影」静默截断 = 尾部记忆直接失效；≥85% 报 WARN；
3. **陈旧标记** —— 高置信模式：上游示例端口 3018、NAS 旧路径 `/vol1/1000/appdata`、
   已删的 `projects/trading`、已下线的 WorkBuddy 定时任务；
4. **文件缺失/无条目**。

```bash
backend/.venv/bin/python scripts/ops/memory_sync.py          # 人类可读
backend/.venv/bin/python scripts/ops/memory_sync.py --json   # 机器可读
backend/.venv/bin/python scripts/ops/memory_sync.py --strict # 有 FAIL 退出码 1
```

### 7.3 调度

| job id | 时点 | 说明 |
|---|---|---|
| `tb_memory_sync` | **每天 07:30** | 跨端体检；报告落 `scripts/trading/logs/memory_sync_<date>.log` |
| `tb_memory_audit` | 每周一 07:30 | 既有：事实探活 + 陈旧引用 + 技能失效（不同日错开） |

有 FAIL 时经 `_push_wb` 推 wb_tasks 看板。launchd 托管进程的 HOME/PATH 不完整，
任务内已显式补齐（`expanduser` 否则会展开到错误位置）。

### 7.4 为什么不做自动同步

三方理由：

1. `memory_audit.py` / `memory_sync.py` 的设计红线就是只读 —— 自动改写是治理事故；
2. 插件对用户级记忆**明确禁止全量重整**（`memory_reorganize` 只适用于项目级，
   且需「超预算 + 冷却 7 天」双门禁）；
3. 两份文件都是用户手写，格式不同（WB 有 `##` 章节、DSH 是扁平条目），
   自动合并的冲突策略难定，出错会覆盖真实内容。

**当前策略：只报不改。** 需要合并时由人确认，或由上层 agent 用 `memory_note_user` 增补。
若要升级为「单向补齐（WB → DSH，只追写不删改）」，须显式改本约定并留回滚备份。
