# AI 开发入口

修改、调试或审查本仓库前，必须完整阅读并遵循根目录的 [`CONTRIBUTING.md`](CONTRIBUTING.md)，其中定义了项目架构、数据契约、数据源插件化、缓存与性能要求、测试矩阵以及 PR 复审和合并标准。

涉及代码二次开发、前端插槽、后端可替换策略、扩展注册或上游升级兼容时，还必须阅读 [`docs/secondary-development.md`](docs/secondary-development.md)。该文档区分当前已实现能力与目标扩展契约；不得根据设计示例虚构尚不存在的 API。

同时遵守以下规则：

- 先理解调用链和现有测试，再进行修改。
- 保持实现简单、改动范围最小，不处理无关问题。
- 不覆盖工作区已有修改，不虚构测试或审查结果。
- 以实际验证结果作为完成标准。

---

# 机器事实与速查（2026-10-23）

> 本段只放**高频操作入口**和**不读就会出错的红线**。细节一律按需查下表，不要凭记忆猜。
> 易变值（数量/版本/端口）真源：`docs/agent-facts.yaml`（带探针，可直接跑验活）。

## 本机速查

| 项 | 值 / 命令 |
| :--- | :--- |
| 真源 | `10.10.10.3`（macOS nuc10，黑苹果 Intel i7-10710U / 32GB）`/Users/admin/projects/tsp` |
| 判活 | `launchctl print gui/$(id -u)/com.tickflow.tsp`（**`launchctl list \| grep tickflow` 查不到属正常**） |
| 重启 | `launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp`，等 `curl :8888/api/health` 返 200（enriched 重算 4~10s） |
| 跑测试 | `cd backend && uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q`（**venv 内无 pytest**） |
| 前端构建 | `pnpm install && pnpm build`；类型检查 `npx tsc --noEmit` |
| 日志 | `data/tsp-stdout.log` / `data/tsp-stderr.log` |
| 登录 | `POST /api/auth/login` 换 cookie `tf_session`；明文 token 在 `data/user_data/auth.json`→`sessions`。**失败 5 次锁 IP 5 分钟** |

## 数据源一句话分工

| 数据 | 来源 |
| :--- | :--- |
| 股票实时行情 | fuyao（aicubes.cn） |
| **ETF/LOF 实时价** | **gtimg**（qt.gtimg.cn）—— fuyao 快照只含股票、TickFlow 是 Free 档，两者都拿不到。**当前只接了 S10 池 11 只，全市场 ETF 实时仍缺**（`etf_symbol_count=0`） |
| 基金净值 | **本地** `data/fund_nav/part.parquet`（LGDB 回退） |
| 股票日K/复权/财务 | fuyao dump |
| 分钟K | gtimg 盘中 + LGDB 盘后（北交所无官方 OHLC，只有 buffer 合成） |
| **ETF 日K（历史）** | **LGDB 回补脚本**（`lgdb_backfill_lof_etf.py`，2005 起 5264 分区）—— **不是 TickFlow**；当日盘中无 ETF 日K |

## 需要细节时读这些

| 想知道什么 | 读哪里 |
| :--- | :--- |
| **数据结构、字段口径、gtimg/LGDB 接口细节、本地目录布局、净值表结构** | **[`docs/data-structure.md`](docs/data-structure.md)** |
| 开放面到底有哪 65 个端点 | `curl "http://127.0.0.1:8888/api/openapi.json?tier=a"`（**规则表是唯一契约源**） |
| 网关 scope 规则 | `backend/app/services/api_gateway.py` 的 `_RULES` |
| LGDB 表名与字段定义 | `scripts/trading/scripts/lgdb_schema.py` |
| 二开变更历史与回滚方式 | `docs/secondary-development-changelog.md` |
| 易变值（job 数、端口、路径） | `docs/agent-facts.yaml` + 跑 `scripts/ops/memory_audit.py` |
| 记忆/技能治理规则 | `docs/agent-memory-skill-governance.md` |
| **重复性流程（加开放端点/验数据源/接 MCP 工具）** | 按需加载 `.agents/skills/` 下的 skill（catalog 只占一行 description，正文用 `skill` 工具载入，不要在会话开始全部读入） |
| scope 定义与功能说明 | `docs/features.md` |
| 本机 data/ 目录实际结构 | 直接 `ls data/`，**不要预存目录树** |

## 红线（不读会出事）

- 🔴 **开放面加规则必须用全路径，不能用前缀**。匹配语义是 `path == prefix or path.startswith(prefix + "/")`，写 `/api/s10` 会连带放开 `/api/s10/config` 这种写端点。契约快照测试 `tests/test_openapi_contract.py` 会拦下无意识变更。
- 🔴 **归档/删除脚本前必须全仓 grep 引用**。删任务 ≠ 只删注册，还要删调用点。
- 🔴 **`git read-tree --reset -u` / `checkout -- .` / `stash drop` 前必须 `tar czf` 备份**（曾静默丢 5 个已改文件）。
- 🔴 **不要在 NAS（10.10.10.10）改代码**。那里只是 5.0G 回滚副本，服务已 inactive。
- 🔴 **`app/services/**` 不得新增反向 `import app.api`**。守卫是「只禁新增」棘轮，不是清零（上游自有 4 处倒挂）。
- 🔴 **全路径 vs 前缀、当日键、polars 按位置对齐** —— 这三个坑的具体机理见 `docs/data-structure.md` 与 `.workbuddy/memory/MEMORY.md`，改数据代码前先看。
