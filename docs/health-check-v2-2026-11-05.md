# 系统健康检查 v2（2026-11-05 重写）

- 对象：`scripts/trading/scripts/system_health_check.py`（Hermes cron `7c8efa44a453`，工作日 16:30）
- 入口链：Hermes cron → `~/.hermes/scripts/system_health_check.sh` → 本脚本，解释器 `scripts/trading/.venv-apple/bin/python3`（3.9.6，Apple 签名，见 `macos-local-network-privacy-2026-10-21.md`）
- 上一版问题诊断：`health-check-stale-assertions-2026-10-21.md`（只诊断未改）；本次按 v0.3.30 现役链路重写

## 一、为什么要重写（旧版实证缺陷）

| 旧项 | 实测证据 | 性质 |
| :--- | :--- | :--- |
| `DB: 数据源可达` 探 `10.10.10.10:8000` | 该端口返回 `<title>web-ui</title>` 的 HTML，断言只判 `status<500` | **假通过**：探的不是数据服务 |
| `系统: hermes cron 任务存在` | 判据 `re.search('ON\|enabled')` 文本匹配 | 校验对象是运维监控任务，不是业务调度 |
| `系统: gateway进程存活` | `ps aux \| grep gateway` | 命中面过宽；TSP 本体完全没查 |
| `cron最近24h失败任务数` | 按**文件 mtime** 筛、统计**整文件** ERROR → 11-04 报 148 条，主体是 10-22~10-30 已修的旧错 | **常年假告警**，真错误被淹没 |
| 日志扫描目录 | 扫 `~/doc/audit`（7 个文件，4 个 8 月停更），`data/tsp-stderr.log`（8.8MB 当日仍在写）从未扫 | 扫错对象 |
| `系统: 数据新鲜度` | 自然日 ≤2/≤3 天 | 周一/长假必误报 |
| `基金净值` 新鲜度 | 取全表 `max(date)` | 踩 `data-structure.md` §五 明写的坑：跨境 T+1 会被掩盖 |

## 二、v2 检查清单（25 项）

| 组 | 项 | 判据 |
| :--- | :--- | :--- |
| A 服务存活 | A1 TSP 面板 | `:8888/health` 200 且 JSON 含 `status`+`version`（`/api/health` 会落到 SPA，禁止探） |
| | A2 LGDB 桥 | `:3021/health` 的 `lgdb_connected is True`（缺键即 FAIL） |
| | A3 eltdx 网关 | `127.0.0.1:8775/health` 的 `ok is True` |
| | A4 TSP 服务进程 | `launchctl print gui/<uid>/com.tickflow.tsp` 含 `state = running` |
| B 调度 | B1 APScheduler 注册数 | AST 解析 `trading_scripts.py` 的 `jobs` 列表长度 == `tsp-stderr.log` 最后一条 `trading scripts jobs registered: N` |
| | B2 Hermes cron | 读 `~/.hermes/cron/jobs.json`：0 启用或任一 paused → FAIL；部分启用 → WARN |
| C 数据新鲜度 | C1 股票日K | 最新分区 == prev_td，或今日盘中 live 且 prev_td 分区存在；rows>0 |
| | C2 ETF 日K | 今日分区须 `today in opens` 且 prev 分区存在；rows>0 |
| | C3 涨停明细 | 19:00 前 >= prev_td，之后 == 今日（非交易日则 prev_td）；rows>0 |
| | C4 市场情绪汇总 | 同 C3 |
| | C5 分钟K | `kline_minute` / `kline_etf_minute` 最新 >= prev_td 且 rows>0 |
| | C6 基金净值 | **按 code 分组**：15 只全覆盖；境内 < prev_td → FAIL；仅跨境（160723/501225/513030/513100/513290）容忍 T+1 → WARN |
| D 数据质量 | D1 ETF 日K 污染守卫 | 最近 5 分区任一 >5000 行 → FAIL（正常 ≈2100）；分区<5 → WARN |
| | D2 raw/enriched 一致 | 最新分区 symbol 集合必须完全相同，空集合 FAIL |
| | D3 LGDB 板块 amount | 每日板块 top5 amount 全部 >0 |
| E LGDB 历史库 | E1 可达 | `7899?cmd=keys&t=每日板块` 返回非空 JSON |
| | E2 关键表非空 | 7 张表 len>0；`资金流水` 改查本地 `data/user_trades/part.parquet`，空 → WARN |
| | E3 日期新鲜 | 板块/概念/情绪 >= prev_td；龙虎榜/两融/净值/`日k` >= prev_td2 |
| F 脚本与日志 | F1 脚本语法 | 调度目标 13 个（正则取自 `trading_scripts.py`）+ 遗留 4 个（preclose_decision / rebuild_holdings / holdings_manager / daily_board_report）；py compile / sh `bash -n` |
| | F2 TSP 日志错误 | `data/tsp-stderr.log` **按行首时间戳**筛 24h，>5 FAIL，1~5 WARN |
| | F3 日志与磁盘 | `tsp-stderr.log` >200MB WARN；`~/doc/audit` >500MB WARN；根分区剩余 <20GB FAIL |
| | F4 持仓读取 | `get_holdings_status()` 可调用 |
| | F5 内存 | `(wired+active+compressor)/total` ≤90% |
| G 配置漂移 | G1 数据源路由 | `preferences.json` 6 个 provider 与 `agent-facts.yaml` `data_source.routing` 一致 |
| | G2 ETF 维表规模 | 维表行数 vs `agent-facts` 记录值，不一致 WARN |

退出码：全通过 0，任一 FAIL 1，WARN 不影响。

## 三、验证方案与证据（2026-11-05）

1. **反向验证 `--self-test`（30 条用例）**：每项检查注入一个确定坏输入（关闭端口 / HTML 假健康页 / 单键 JSON / 缺键桥 / 非交易日当日分区 / 境内净值落后 / 阈值收紧 / 假日志 / 假 preferences），断言必须 FAIL。要求只有 `AssertionError` 计入检出，其他异常（NameError/TypeError）计漏检。
   - 结果：`SELFTEST 🟢 全部 30 项坏输入均被检出`，exit 0
2. **真实运行**：wrapper 端到端跑通，`🟢 全部 25 项通过`，2 项 WARN（C6 跨境 T+1、G2 维表增长），耗时 18~19 秒
3. **独立审计**：两轮（codex 独立会话 + 逐项变更清单）。第一轮判 FAIL，指出 9 组问题（A1 `/api/health` 兜底、A2 缺键放行、C2 无交易日约束、C6 T+1 误用于境内、self-test 任何异常都算检出、空分区假通过、旧 4 脚本与 `日k`/日志目录被丢、B2/D1/F5/F2 判据偏松）；逐条复核确认后修复。第二轮仅剩 A1 的 `and/or` 一处，已修并补自测用例。
4. **限制**：`opencode` 已停用（`opencode.disabled`），magpie 网关仅 3 个 deepseek 模型 → 审计为**同模型不同进程**，非跨模型审计；已用逐条重跑复核补足。

## 四、已知限制

- `--self-test` 中 A1/A2 用例依赖本地临时 HTTP stub（绑定端口 0，`finally` 关闭），正常路径无泄漏。
- F2 只统计带时间戳前缀的日志行；若 TSP 日志格式变更需同步正则。
- F1 的脚本清单由正则提取 `_venv_py("x.py")` / `_bash("x.sh")` 双引号字面量；改成单引号或变量会漏检（届时需同步正则）。
- 直接 `python3 system_health_check.py` 会因缺 `requests` 退出码 2 并提示走 wrapper（生产入口无影响）。
