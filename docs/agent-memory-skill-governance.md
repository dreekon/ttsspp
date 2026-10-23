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
| **TSP** | 业务事实、代码约定、数据源、调度时点 | `~/projects/tsp/.agents/skills`（3 项，2026-10-23 建） | 不写其他 agent 的运维细节 |
| **Hermes** | 跨进程运维、调度治理、hermes 自身配置 | `~/.hermes/skills`（70 项，唯一 owner） | 不写 TSP 业务细节，只写怎么观测它 |
| **WorkBuddy** | 个人办公、会话上下文；**定时任务已于 2026-10-20 全部下线** | `~/.workbuddy/skills`（7 项，实体目录 —— 10-20 已从软链改为实体） | 不再承担定时任务 |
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

### 3.1 项目级技能载体与沉淀准入（2026-10-23 落定）

**载体**：`/Users/admin/projects/tsp/.agents/skills/<name>/SKILL.md`（DSH `project-agents`，Rank 200）。
DSH 只扫**项目根顶层**这四个根：`<root>/.dsh/skills`(100) → `<root>/.agents/skills`(200)
→ `~/.dsh/skills`(400) → `~/.agents/skills`(500)。**不递归** `**/SKILL.md`。
必填 frontmatter `name` + `description`，可选 `whenToUse`；缺失时 DSH 只打 warn 日志并**静默忽略**。

### 3.0 触发机制：模型只看得见 `description`（2026-10-23 查源码确认）

**结论：不需要用户 @ 或点名，agent 靠 `description` 自己判断要不要加载。** 但前提是
触发条件必须写在 `description` 里。

DSH 的三处实现（`@deepseek-ai/dsh-tool-skill` 与 `dsh-skill`）：

| 环节 | 行为 | 对写 skill 的影响 |
|---|---|---|
| catalog 注入 | 每轮把 `- \`name\`: <description>` 一行注入 `<available_skills>`，**只取 `description`** | `description` 是唯一的触发入口 |
| `whenToUse` | **完全不进模型上下文**（`dsh-tool-skill` 里零引用），只经 API 给前端 UI 展示 | 写在那里等于白写 |
| 加载 | 模型按 catalog 判断匹配 → 主动调 `skill` 工具 → 正文进上下文 | 正文按需加载，不占常驻预算 |
| 用户点名 | 消息里的 `/name` token 会被正则 `(^\|\s)\/([a-z0-9-]+)(?=\s\|$)` 捕获并**强制注入**该 skill | 这是「保险」，不是必需路径 |

**硬约束**：`description` 会被截断到 **500 字符**（`catalogDescriptionMaxLength`），
超出部分静默丢失。所以触发条件要写在**前 500 字符内**，别把「包含什么」放在「什么时候用」之前。

**正确写法**（把用户的原话场景塞进 description，而不是写抽象的「适用于…」）：

```yaml
# ❌ 触发词缺失，模型只能靠猜
description: 关于数据源验证的 skill。

# ✅ 列举用户真会说的症状，模型按字面匹配就能命中
description: 数据源有没某类数据、或接口返回空/报错时用（含「LGDB 返回空」
  「ETF 拿不到实时价」「字段量级差 100 倍」「接口 404/400」）。
```

**验证方式**：改完 `description` 后，catalog 会在下一次注入时自动刷新（无需重启），
从 `<available_skills>` 里看那行是否已变 —— 变了就说明模型下次能看到。

**反例（2026-10-23 实际犯过）**：三个 skill 的触发条件全写在 `whenToUse`（145~273 字符），
`description` 只写了「包含什么」，模型看不到触发场景 → 必须靠用户记住名字才能用上。

**「自动生成 skill」不存在，也不该做**。Hermes 那 70 个 skill 的实际机制是*agent 在会话中主动沉淀*，
不是定时任务生成（它仅有的两条 cron 都是**治理**已有 skill：拆分/合并/查失效）。
照搬「鼓励随手沉淀」的代价已实测：Hermes 现役 skill 里 113 处指向已删的 `projects/trading`。

**四条准入标准（全部满足才写 skill）**：

| 条件 | 反例（不沉淀） |
|---|---|
| 同一件事**做过 2 次以上**，或踩坑**耗时 > 30 分钟** | 一次性的查询命令 |
| 是**流程 / 判定逻辑**，不是**事实** | 「端口是 8888」（→ `agent-facts.yaml`） |
| 写完能**验证**（有明确成功判据 / 可跑的命令） | 「注意性能」 |
| **不会 3 个月内过期** | 「当前有 26 个 job」 |

**写法必须是「规则性」而非「描述性」**（照 Hermes 的转换规范）：

| ❌ 描述性 | ✅ 规则性 |
|---|---|
| 「用户对数据不准很反感」 | 「任何回测对比前先复现基线，数字对不上就说明数据源或代码错了」 |
| 「有时候会失败」 | 「改完仍 403 → 没重启 TSP（网关是进程内规则表）」 |

每条主张后必须跟**可执行/可验证**内容；不写「注意/小心/适当」这类无法验证的措辞。

### 3.2 知识该落哪一层：先问「下次会不会再遇到」

这是最容易搞错、也最容易产生重复表述的一步。**默认往 skill 放，不是往记忆放**：

| 知识形态 | 归属 | 判据 |
|---|---|---|
| **流程 / 判定 / 排查步骤**（「怎么验」「怎么改」「怎么判真假」） | **skill** | 下次遇到同类任务会重跑一遍 |
| 易变事实（端口、数量、路径、版本） | `docs/agent-facts.yaml`（带探针） | 会自己变 |
| 结构性事实（数据源分工、目录布局、字段口径） | `docs/data-structure.md` 等 | 改动时要同步、不常变 |
| 决策原因 / 事故教训 / 红线 | `MEMORY.md` | 「为什么这样」、不可违反 |
| 当日过程 | 工作日志 | 只服务当天 |

**反例（2026-10-23 实际犯过）**：把「LGDB 适配层必须 POST + `symbols/start_time/end_time`」
「volume 股→手换算函数不统一」「硬缺口要按 source 判真」这类**可复用的排查流程**
先写进了 `MEMORY.md` 和 `data-structure.md`。这是错的——它们是「下次还会重跑的动作」，
应进 skill。结果：记忆为容纳它们超预算（10152 B > 8000 B），被迫压缩两轮。

**正确顺序**：

1. 这次踩的坑是**动作/流程**吗 → 写 skill（含可复制命令 + 明确判据）
2. 是**事实**吗 → 写 `agent-facts.yaml`（带探针）或 `data-structure.md`
3. 是**为什么**吗 → 写 `MEMORY.md` 一句
4. **三者都别重复写**：skill 里只链接「详见 docs/xxx」，不复制口径表

**skill 里写数字的硬约束**（2026-10-23 事故）：**不要写会随盘中变化的计数**。
反例：写「10-23 分区 BJ 行数 = 37061」，而同一天下午实测已涨到 40591 → 文档自己变成假信息。
正确写法是**比例 / 构成式判据**：「`source` 里出现 `gtimg`/`lgdb` 才算官方数据，
只有 `intraday_buffer` = 快照合成」。

**TSP 现有 3 个 skill**（2026-10-23 建，均来自真实踩坑）：

| skill | 沉淀的流程/坑 |
|---|---|
| `tsp-add-open-endpoint` | 前缀规则会连带放开 `/config` 写端点；只断言「开了」不够，必须同时断言「没开」 |
| `tsp-verify-data-source` | 五条实测探针（含 3021 适配层必须 POST）；字段口径验法（volume 股手、pre_close、股本）；硬缺口按 `source` 判真；401 时复用 `auth.json` 会话 |
| `tsp-wire-mcp-tool` | 参数名不符被**静默忽略**（`limit` vs `days` → 返回体差 10 倍）；`insert` 语法；改 `.py` 后子进程不重建 |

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

### 4.1 技能专有检查（`scripts/ops/memory_sync.py` 的 L1，2026-10-23 新增）

`memory_audit.py` 只扫 `skill_dirs` 的**失效引用**；`memory_sync.py` 的 L1 补四个它没有的维度
（因为它要判「技能是否真的会被 DSH 注册」）：

| 检查 | 级别 | 为什么必须有 |
|---|---|---|
| frontmatter 缺失/不完整（无 name 或 description） | P1 | DSH **静默忽略**，目录里有但 catalog 里没有 |
| 技能名重复 / 与目录名不一致 | P1 / P2 | 同名后者覆盖前者，catalog 里少一个 |
| 体积 > 3000 tok（软阈值 2000） | P2 / P3 | 正文按需加载，但单次载入会挤占上下文 |
| 引用了不存在的绝对路径 | P2 | 命令照抄就失败，技能最容易腐化的形态 |
| 写死易变事实（旧端口/旧路径） | P3 | 应改为引用 `agent-facts.yaml` 的 key |

**验证方式**（别只看「跑通没报错」）：往临时技能根注入 6 类故障（无 frontmatter、缺 description、
失效路径、超大、同名重复、含 `/vol1` 旧路径），确认 7 条 finding 全部命中 —— 只报 0 条
既可能是「真干净」也可能是「检查器没跑到」，必须用故障注入区分。

`skill_dirs` 的真源是 `docs/agent-facts.yaml` 的 `audit.targets`：**必须写真实存在的目录**。
2026-10-23 修复前 `workbuddy.skill_dirs` 指向不存在的 `/Users/admin/data/projects/_shared/skills`，
导致 WorkBuddy 的 7 个 skill 从未进过体检（`memory_audit` 只报 WARN 就从它身上走过去了）。

---

## 五、硬性规则（五条）

1. **易变事实只写 `docs/agent-facts.yaml`**，记忆里写 key 不写值。改了值必须顺手改 `verified_at`。
2. **每台机器的 MEMORY.md 上限 8 KB**，超限先删过期条目（超了会被注入时截断，等于部分记忆直接失效）。
3. **迁移、改路径、改端口之后必须跑一次体检**，不看报告不算完。
4. **技能只由 owner agent 修改**，其他 agent 只读；跨域改是事故。
5. **动 skills 目录（尤其改软链）后要确认目标真实存在** —— WorkBuddy 曾因 `~/.workbuddy/skills`
   软链悬空导致启动管线 ENOENT、调度器静默不启动（界面正常、只有自动化全停，极难从表象发现）。
   该目录已于 2026-10-20 23:33 从软链改为**实体目录**，此坑现在只在「重新建软链」时适用。

---

## 六、当前基线

### 6.1 首跑（2026-10-20）

18 项检查，**FAIL 2 项，均为历史技能残留，等 owner 处理**：

| 位置 | 问题 | 处理建议 |
|---|---|---|
| `~/.hermes/skills` 5 个技能 | `trading` 120 处、`financial` 3、`mandatory-audit-workflow` 1、`swarm-checklist-template` 1、`workflow` 1 指向已删的 `projects/trading` / `/vol1` | 由 Hermes 侧批量改指向 `tsp/scripts/trading`；`trading` 体量大，建议先修高频引用的路径表 |
| `~/.workbuddy/skills` 3 个技能 | `tick-stock-panel-dev` 14、`nas-hosted-project-upgrade` 6、`gitea-mirror-backup` 1 全是 NAS 时代路径 | 前两个是 TSP 二开/升级技能，路径已全错，建议改名为 `tsp-*` 并重写路径 |
| `~/.hermes/skills` 18 个技能 | 引用了不存在的绝对路径（WARN，多为历史产物路径） | 低优先，随下次瘦身一起清理 |

TSP 自身已归零：MEMORY.md 19.6 KB → 4.9 KB，陈旧引用 0，事实探活 11/11 通过。

### 6.2 复核（2026-10-23）

**25 项检查，FAIL 7 项**。与首跑相比多的 2 个 FAIL 是**修好检查器后新暴露的**，不是新问题：

| 变化 | 说明 |
|---|---|
| 首跑漏报 `~/.workbuddy/skills` 3 个技能 | `agent-facts.yaml` 登记的路径不存在，检查器只 WARN 就走了 → 已改为真实目录，**7 个 skill 首次进体检** |
| 新增 TSP 技能检查 | `.agents/skills` 3 个 skill 全部 PASS（frontmatter 合法、无失效引用、体积 1.1K/1.3K/1.3K tok） |
| `tsp.scheduler.job_count` FAIL | 探针 grep 不到「trading scripts jobs registered: N」，日志格式已变，探针需重写 |
| hermes.cron / workbuddy.automations 计数 FAIL | 实测 7/7/1/1 vs 登记 8/5/0/0，属登记值过期，非事故 |

**结论**：TSP 本体（记忆 + 技能）全绿；剩余 FAIL 全在**其他 owner 的历史技能**与**过期计数**，
按第五条第 4 款不在本轮处理范围内。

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
