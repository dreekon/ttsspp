# AI 开发入口

修改、调试或审查本仓库前，必须完整阅读并遵循根目录的 [`CONTRIBUTING.md`](CONTRIBUTING.md)，其中定义了项目架构、数据契约、数据源插件化、缓存与性能要求、测试矩阵以及 PR 复审和合并标准。

涉及代码二次开发、前端插槽、后端可替换策略、扩展注册或上游升级兼容时，还必须阅读 [`docs/secondary-development.md`](docs/secondary-development.md)。该文档区分当前已实现能力与目标扩展契约；不得根据设计示例虚构尚不存在的 API。

同时遵守以下规则：

- 先理解调用链和现有测试，再进行修改。
- 保持实现简单、改动范围最小，不处理无关问题。
- 不覆盖工作区已有修改，不虚构测试或审查结果。
- 以实际验证结果作为完成标准。

---

# 机器事实与速查（2026-11-05）

> 本段只放**高频操作入口**和**不读就会出错的红线**。细节一律按需查下表，不要凭记忆猜。
> 易变值（数量/版本/端口）真源：`docs/agent-facts.yaml`（带探针，可直接跑验活）。
> **本表每条命令都经过实测**（2026-11-05 全表复核）；改本表前先跑一遍，不要把「看着对」的命令写进来。

## 本机速查

| 项 | 值 / 命令 |
| :--- | :--- |
| 真源 | `10.10.10.3`（macOS nuc10，黑苹果 Intel i7-10710U / **48GB**）`/Users/admin/projects/tsp` |
| **当前版本** | **以 `cat VERSION` 为准**。主线分支是 `main`（2026-11-05 由 `main-custom` 重命名；更早叫 `upstream/v0.3.17` / `port/nas-a-tier`）。**分支名不含版本号**，判断版本只看 `cat VERSION` / `git describe --tags`（后者形如 `v0.3.33-3-g1a2b3c4d`，含 tag 之后的提交数，不是精确 HEAD 版本号）。旧的 v0.3.8 回退快照保留在 tag `pre-v0.3.9-upgrade-20261020` |
| 判活 | `launchctl print gui/$(id -u)/com.tickflow.tsp` 含 `state = running`。`launchctl list \| grep tickflow` 也能查到（当前 6 个单元，含主服务 `com.tickflow.tsp`） |
| **健康端点** | **只认 `/health`**：`curl -fsS http://127.0.0.1:8888/health` 返回 `{"status":"ok","version":...}`。**不要用 `/api/health`** —— 后端没有该路由，请求会被 SPA catch-all 接住，返回 `200 text/html` 的 `index.html`，看着像活的其实不是接口（路由定义 `backend/app/api/routes.py:69`，catch-all `backend/app/main.py:819`） |
| 重启 | `launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp`，然后轮询 `curl -fsS :8888/health` 直到 `status=="ok"`（enriched 重算 4~10s） |
| 跑测试 | `cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q`（**venv 内无 pytest**）。`env -u` 三个变量不能省：Hermes/agent 上下文里 `PYTHONPATH` 指向 3.14 的 site-packages，会串进 3.11 的 pytest 子进程，报 324 个 collection error（`pydantic_core` ImportError），看着像代码坏了其实只是环境污染 |
| 前端构建 | **必须 `cd frontend`** 再 `pnpm install && pnpm build`；类型检查 `npx tsc --noEmit`。**仓库根没有 `package.json` / `pnpm-lock.yaml`**，在根跑 `pnpm build` 会报 `ERR_PNPM_NO_IMPORTER_MANIFEST_FOUND`，在根跑 `pnpm install` 会凭空生成 manifest 垃圾文件 |
| 日志 | `data/tsp-stdout.log` / `data/tsp-stderr.log` |
| 登录 | `POST /api/auth/login` 换 cookie `tf_session`；明文 token 在 `data/user_data/auth.json`→`sessions`。**失败 5 次锁 IP 5 分钟** |

## 数据源一句话分工

> 2026-11-01 实测复核。**易变计数不要写死在本表**——覆盖只数会变，以 `docs/agent-facts.yaml` 与实测为准。

| 数据 | 来源 | 备注 |
| :--- | :--- | :--- |
| **股票/各资产日K、复权、分钟K、财务、五档** | **axdata**（`127.0.0.1:8666`，本机常驻数据平台） | 2026-11-09 23:57 起六项路由全部切到 axdata，适配层 `backend/app/plugins/axdata/`。实时报价已开启（`realtime_quotes_enabled=true`，2026-11-17 实测） |
| ETF 日K 历史回补 | AxData 回补（`services/axdata_backfill_lof_etf.py`） | `daily.vol` 已是手，**不再 ÷100**。当日盘中由 `intraday_persist.py` 分钟聚合写 `gtimg_agg`，次日转正 |
| **ETF/LOF 实时价** | **gtimg**（qt.gtimg.cn），经桥 `10.10.10.10:3021/realtime` | 路由切 axdata 后**这条不变**：ETF 实时仍走桥。实现是 `quote_service._fetch_etf_realtime_via_bridge()`（`services/gtimg_realtime.py` 已于 2026-10-26 删除，别再引用）。覆盖数以 `docs/agent-facts.yaml` 和健康检查为准，本表不写死 |
| 分钟K | axdata（路由 `minute`/`full_minute`） | 北交所**有**（2026-11-20：TSP 356 只 `.BJ`、source 全为 `axdata`）。真实缺口是 2026-01-21~2026-06-30 共 104 个交易日两侧同时零 BJ（`docs/known-gaps.yaml` 的 `bj-minute-missing-2026-11-10`）。判缺口看 `source` 不看行数 |
| 净值 / 板块 / 情绪 / 龙虎榜 / 涨停 | **axdata**（`fund_nav` / `market_mood` / `dragon_tiger_stock`·`dragon_tiger_seat` / `limit_board`）+ 本地 ext 表 | 板块/概念在本地 ext 表（`data/ext_data/ext_hy_ths`、`ext_gn_ths`）。**LGDB 已于 2026-11-22 停用**：数据源配置已删除、多数 LGDB 采集/分析脚本已停用（文件仍保留）；两融 `collect_margin` 仍依赖 `lgdb_client.py`/`lgdb_writer.py`，`collect_nav_morning.py` 与 `daily_board_review_v6.py` 文件仍在库且仍被现有调度引用，另行处理；读服务 `10.10.10.10:7899` 不可达 |
| 两融 | **LGDB**（NAS `10.10.10.10:7899`，`daily_margin`） | **唯一保留的 LGDB 依赖**——AxData 16 张表里没有两融。端点当前不可达，`collect_margin.py` 保留待上游恢复。详见 `scripts/trading/scripts/lgdb_schema.py` |
| 五档盘口 | **tdxquant**（通达信 TdxAiData） | 需 `TDXQUANT_API_KEY`，**当前未配置 → 灰显不可切换** |
| 交易日历 | 通达信日历 → `data/trading_calendar/` | 独立表，服务 `backend/app/services/trading_calendar.py` |

**当前生效路由只认 `data/user_data/preferences.json`**，不要从本文件抄 provider 名（2026-11-09 切换 axdata 时正因为文档滞后一周才被审核发现）。一键核对：

```bash
backend/.venv/bin/python scripts/ops/probe_data_routing.py --check
```

探针打印实际路由并与 `docs/agent-facts.yaml` 的 `data_source.routing.probe_values` 逐字比对，不一致即退出码 1。
`full_minute` 历史上一度指向已下线的源、语义上有问题（当日恒空），见遗留待办。

## 需要细节时读这些

| 想知道什么 | 读哪里 |
| :--- | :--- |
| **数据结构、字段口径、gtimg/AxData 接口细节、本地目录布局、净值表结构** | **[`docs/data-structure.md`](docs/data-structure.md)** |
| 开放面有哪些端点 | `curl "http://127.0.0.1:8888/api/openapi.json?tier=a"`（**规则表是唯一契约源**；端点数会随二开增长，别在文档里写死数字——2026-11-05 实测 77 个 path / 83 个 method+path 操作） |
| 网关 scope 规则 | `backend/app/services/api_gateway.py` 的 `_RULES` |
| 两融（`daily_margin`）表名与字段定义 | `scripts/trading/scripts/lgdb_schema.py`（LGDB 下线后仅剩这一张表） |
| 二开变更历史与回滚方式 | `docs/secondary-development-changelog.md` |
| 易变值（job 数、端口、路径） | `docs/agent-facts.yaml` + 跑 `scripts/ops/memory_audit.py` |
| 记忆/技能治理规则 | `docs/agent-memory-skill-governance.md` |
| **重复性流程（加开放端点/验数据源/接 MCP 工具）** | 按需加载 `.agents/skills/` 下的 skill（catalog 只占一行 description，正文用 `skill` 工具载入，不要在会话开始全部读入） |
| scope 定义与功能说明 | `docs/features.md` |
| 本机 data/ 目录实际结构 | 直接 `ls data/`，**不要预存目录树** |

## 红线（不读会出事）

- 🔴 **开放面加规则必须用全路径，不能用前缀**。匹配语义是 `path == prefix or path.startswith(prefix + "/")`，写 `/api/s10` 会连带放开 `/api/s10/config` 这种写端点。契约快照测试 `backend/tests/test_openapi_contract.py` 会拦下无意识变更。
- 🔴 **归档/删除脚本前必须全仓 grep 引用**。删任务 ≠ 只删注册，还要删调用点。
- 🔴 **`git read-tree --reset -u` / `checkout -- .` / `stash drop` 前必须 `tar czf` 备份**（曾静默丢 5 个已改文件）。
- 🔴 **不要在 NAS（10.10.10.10）改代码**。那里是**数据读服务 + 采集端**（stockdb 7899 / 桥 3021），代码真源只有本机 `/Users/admin/projects/tsp`；NAS 上**没有 `tsp.service`**（2026-11-05 实测：在跑的是 `stockdb.service`、`lgdb-tsp-bridge.service`；旧的 `/vol1/1000/appdata/tsp` 副本已清理）。**LGDB 已于 2026-11-22 在 TSP 侧全面下线**，NAS 上的服务本体不归本仓库管。
- 🔴 **`app/services/**` 不得新增反向 `import app.api`**。守卫是「只禁新增」棘轮，不是清零（上游自有 **5 处**倒挂，见 `backend/tests/test_layering_no_service_to_api.py` 的 `ALLOWLIST`：v0.3.9 的 4 处 + v0.3.24 新增 `quote_service → api.regime`）。
- 🔴 **全路径 vs 前缀、当日键、polars 按位置对齐** —— 这三个坑的具体机理见 `docs/data-structure.md` 与 `.workbuddy/memory/MEMORY.md`，改数据代码前先看。

---

## 按任务找现行契约

- 对接已部署的 TSP、选择 MCP 或调用 Open API，先读 [AI 接入指南](docs/ai-integration.md)。
- 编写可导入的配置、指标、资源或插件，先查 [文档导航](docs/README.md) 和 [统一导入](docs/extension-packages.md)，再读对应契约。
- 运行策略回测或引擎研究，先核对 [回测证据](docs/backtest-evidence.md) 与 [引擎研究](docs/engine-platform/workbench-research-jobs.md)。配置、包版本和验收结果按目标部署实际返回值记录。
