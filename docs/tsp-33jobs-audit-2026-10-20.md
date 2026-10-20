# TSP 侧任务审计（2026-10-20，tb_ta_check 已删 → 现 32 件）

> 口径：`docs/task-matrix-2026-10-20.md` 里「进 TSP」的任务 = **8 条框架 job + 24 条 trading job（现 32 件）**。
> 原为 25+8=33，2026-10-20 23:35 按决议删除 `tb_ta_check` 后为 24+8=32。
> 数据来源：`backend/app/jobs/daily_pipeline.py`（框架）、`backend/app/jobs/trading_scripts.py`（trading）、
> `scripts/trading/logs/*_2026-10-20.log`（执行结果）、`data/backend.log`（进程日志）。

---

## 一、先回答三个问题

| 你的问题 | 答案 |
|---|---|
| **分别是哪些** | 8 框架 + 24 trading（32 件），见第二节全表 |
| **有直接就是 TSP 功能的吗** | **29 件的全部都是**。只有 **3 件**是本轮从外部迁入，其余 29 件是 TSP 早就有的原生 job，不是"迁进来"的 |
| **有需要去掉的吗** | **`tb_ta_check` 已按决议删除**；另外发现 **18 件根本没在跑**，这才是要处理的事 |
| **有需要合并的吗** | **5 组、13 个 job 跑的是同一份脚本**，最值的是新闻链 10→3 |

---

## 二、33 件全表

### 2.1 框架 job（8 件，`daily_pipeline.py`）—— 全部 TSP 原生，全部健康

| # | job id | 时点 | 作用 | 状态 |
|---|---|---|---|---|
| F1 | `pre_market_instruments` | 工作日 09:10 | 盘前刷 `instruments` 维表（代码/名称/板块映射） | ✅ |
| F2 | `depth_finalize` | 工作日 15:02 | 收盘盘口快照定版 | ✅ |
| F3 | `intraday_buffer_persist` | **每 5 分钟** | 分时缓冲落盘；内部有 `not_in_session` 守卫 | ✅ |
| F4 | `intraday_buffer_persist_final` | 工作日 15:31 | 收盘最后一次强制落盘 | ✅ |
| F5 | `daily_pipeline` | 工作日 15:35 | 日线 dump 落库 + enriched 重算 | ✅ |
| F6 | `reprobe_capabilities` | **每 60 分钟** | 探 fuyao/LGDB/ETF 各源可用性与档位 | ✅ 无时段守卫，24×7 |
| F7 | `s10_premium_push` | **每 30 分钟** | 10 只 LOF 溢价率监控推送；内部有 `not_in_session` 守卫 | ✅ |
| F8 | `scheduled_review` | 工作日 15:40 | LLM 定时复盘（流式 + 落盘 + 推飞书） | ✅ 需 AI Key |

### 2.2 trading job · TSP 原生（21 件）

按执行器分三类，**这是健康度的分水岭**：

| # | job id | 时点 | 脚本 | 执行器 | 状态 |
|---|---|---|---|---|---|
| T01 | `tb_briefing_materials` | 08:25 | `hermes_scripts/briefing_materials.sh` | `_bash` | ⚠️ 半失败（1675B 有输出但内部调 news_collect_seg 失败） |
| T02 | `tb_news_input_0830` | 08:30 | `hermes_scripts/news_analysis_input.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T03 | `tb_news_briefing` | 08:35 | 内置 LLM | Python | ✅ |
| T04 | `tb_nav_morning` | 09:13 | `collect_nav_morning.py` | `_venv_py` | ❌ venv 不存在 |
| T05 | `tb_opening_call` | 09:30 | `opening_call_report.py` | `_venv_py` | ❌ venv 不存在 |
| T06 | `tb_midday_scan` | 11:30 | `midday_scan.py` | `_venv_py` | ❌ venv 不存在 |
| T07 | `tb_news_seg_1400` | 14:00 | `hermes_scripts/news_collect_seg.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T08 | `tb_news_input_1410` | 14:10 | `hermes_scripts/news_analysis_input.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T09 | `tb_news_midday` | 14:15 | 内置 LLM | Python | ✅ |
| T10 | `tb_precollect_1445` | 14:45 | `collect_remote_aux.py` | `_venv_py` | ❌ venv 不存在 |
| T11 | `tb_daily_1450` | 14:50 | `daily_1450_combined.py` | `_venv_py` | ❌ venv 不存在 |
| T12 | `tb_akshare_1535` | 15:35 | `akshare_collect.py` | `_venv_py` | ❌ venv 不存在 |
| T13 | `tb_remote_aux_1535` | 15:35 | `collect_remote_aux.py` | `_venv_py` | ❌ venv 不存在 |
| T14 | `tb_margin_1810` | 18:10 | `scripts/collect_margin.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T15 | `tb_news_seg_1830` | 18:30 | `hermes_scripts/news_collect_seg.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T16 | `tb_news_input_1840` | 18:40 | `hermes_scripts/news_analysis_input.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T17 | `tb_news_evening` | 18:45 | 内置 LLM | Python | ✅ |
| T18 | `tb_board_review` | 19:00 | `hermes_scripts/daily_board_review.sh` | `_bash` | ❌ rc=1 `/vol1` |
| T19 | `tb_akshare_2206` | 22:06 | `akshare_collect.py` | `_venv_py` | ❌ venv 不存在（backend.log 实证） |
| T20 | `tb_remote_aux_2220` | 22:20 | `collect_remote_aux.py` | `_venv_py` | ❌ venv 不存在（backend.log 实证） |
| T21 | `tb_news_seg_2221` | 22:21 | `hermes_scripts/news_collect_seg.sh` | `_bash` | ❌ rc=1 `/vol1` |

### 2.3 trading job · 本轮迁入（3 件，原 4 件，`tb_ta_check` 已删）

| # | job id | 时点 | 来源 | 状态 |
|---|---|---|---|---|
| M1 | `tb_collect_report` | 工作日 18:50 | Hermes A17 数据采集日报 | ✅ 已改用 `/usr/bin/python3` 绕开坏 venv，端到端验过 |
| M2 | `tb_week_review` | 周六 10:00 | WorkBuddy B18 A股周末复盘 | ✅ |
| M4 | `tb_memory_audit` | 周一 07:30 | 自建（替代 WorkBuddy 记忆治理） | ✅ |

---

## 三、健康度：33 件里只有 15 件真在跑

| 分组 | 件数 | 说明 |
|---|---|---|
| ✅ 正常工作 | **14** | 框架 8 + Python 原生 3（T03/T09/T17）+ 迁入 3 |
| ❌ 因坏 venv 全死 | **9** | T04/T05/T06/T10/T11/T12/T13/T19/T20 |
| ❌ 因 `/vol1` 硬编码全死 | **8** | T02/T07/T08/T14/T15/T16/T18/T21 |
| ⚠️ 半死 | **1** | T01 briefing_materials（自身能跑，内部调用的采集失败） |

**17 件硬失败、1 件半死，占比 56%（32 件中 18 件）。** 这不是"归属判断错了"，是"迁进来之后环境没跟上"——
脚本族从 NAS 搬过来时，`.venv` 和 shell 脚本里的绝对路径都是 Linux 时代的，没人改。

---

## 四、合并候选：5 组、13 个 job 跑同一份脚本

| 脚本 | 同一脚本的 job | 件数 | 建议 |
|---|---|---|---|
| `news_collect_seg.sh` | T07 14:00 / T15 18:30 / T21 22:21 | 3 | **合并进 slot 流水线** |
| `news_analysis_input.sh` | T02 08:30 / T08 14:10 / T16 18:40 | 3 | **合并进 slot 流水线** |
| LLM 分析（3 个内置函数） | T03 08:35 / T09 14:15 / T17 18:45 | 3 | 同上 |
| `collect_remote_aux.py` | T10 14:45 / T13 15:35 / T20 22:20 | 3 | 保留但**缩小 14:45 的采集范围** |
| `akshare_collect.py` | T12 15:35 / T19 22:06 | 2 | 22:06 改**条件补采** |
| `intraday_buffer_persist` | F3 每 5 分钟 / F4 15:31 | 2 | 合一（内部判断收盘） |

### 4.1 新闻链是最大收益：10 → 3

现在早报/盘中/盘后三轮，每轮都是「采集 → merge → LLM 分析」三个独立 job 掐着点跑：

```
08:25 briefing_materials ─┐
08:30 news_input ─────────┼─→ 08:35 LLM 早报
                          │
14:00 news_seg ───────────┐
14:10 news_input ─────────┼─→ 14:15 LLM 盘中
                          │
18:30 news_seg ───────────┐
18:40 news_input ─────────┼─→ 18:45 LLM 晚间
22:21 news_seg ───────────┘（补采，供次日早报）
```

三步之间只隔 5~10 分钟，一旦上游慢了（`news_collect_seg.sh` 目前必失败），
下游 LLM 拿到的是空素材，**但 LLM 这一步仍然"成功"并推送一份没有素材的早报**——
这是最隐蔽的失效模式：链路断了，报告照样发。

合并方案：一个 slot 一个 job，内部顺序执行 采集 → merge → 分析，任一步失败则**整段跳过并明确报错**，
而不是让 LLM 拿空素材写出"今天没有重要新闻"。9 个 job → 3 个。

### 4.2 akshare / remote_aux 的"主采 + 补采"

- `akshare_collect.py` 15:35 与 22:06 跑**完全相同的命令**。22:06 的意义是"补盘中缺失"，
  应当改成**先查当日报表覆盖度，缺才补**，否则每天无条件多跑一次全量。
- `collect_remote_aux.py` 14:45 那次是**有消费者的**：14:50 的 `s10_live_signal.py` 要读
  `daily_market` 算市场量比（`s10_live_signal.py:699` 明确写着"daily_market 数据不可得时降级"）。
  所以不能删，但 14:45 只需采 `daily_market` 一张表，不必把板块/概念一起拉。

---

## 五、可以去掉的吗

严格按"有没有消费者"审，**只有 1 件存疑**：

| 任务 | 判定 | 理由 |
|---|---|---|
| ~~`tb_ta_check` 每日 02:00~~ | **✅ 已删除**（2026-10-20 23:35） | 只对 `~/projects/trading-agents` 做 `git fetch` 比对，不维护该仓库就是每天一次空跑。已移除 job 注册 + `_ta_check` 函数，service 归档到 `backend/app/services/.archive/` |
| `tb_precollect_1445` | **不能删** | 14:50 的 `s10_live_signal` 要读它写的 `daily_market` |
| `tb_news_seg_2221` | **不能删** | 产物是滚动 24h 窗口，供**次日 08:35 早报**消费 |
| `reprobe_capabilities` | **不建议删** | 但建议加时段守卫：现在 24×7 每小时探一次源（168 次/周，含凌晨）。F3/F7 内部都有 `not_in_session`，只有它没有 |

**结论：可删的只有 1 件，已删；其余没有需要"去掉的任务"，只有需要"去掉的空跑时段"和"需要修的坏环境"。**

---

## 六、本轮发现的一个连锁事故（已修复）

上一轮按"ETF 动量扫描是半成品，删掉"的决议，把 `market_scan.py` 移进了 `.archive/`。
但 **它同时是 `daily_1450_combined.py`（14:50 收盘信号合并）的第 2 个子步骤**：

```python
SECTIONS = [
    {"title": "【S10 信号】",       "cmd": [VENV_PY, ".../s10_live_signal.py"]},
    {"title": "【全市场动量扫描】",  "cmd": [VENV_PY, ".../market_scan.py"]},   # ← 被归档
    {"title": "【大盘/板块复盘】",  "cmd": [VENV_PY, ".../daily_board_review_v6.py"]},
    {"title": "【板块资金流】",     "cmd": [VENV_PY, ".../ths/ths_hy_moneyflow.py", "--print-report"]},
]
```

**已立即恢复文件**（`scripts/market_scan.py`，12109B，已核实存在）。

同时确认：`daily_1450` 现在**四段全跑不了**——它用 `VENV_PY`（坏的 Linux venv），
且第 2 段 `cwd` 还指着 `/vol1/1000/appdata/tsp/scripts/trading`（不存在），
`market_scan.py` 自己还 `sys.path.insert(0, '/vol1/1000/appdata/backtest/etf_v7')` 去 import
`common.build_calendar / _weighted_slope`（NAS 上才有）。

所以 14:50 那份报告今天是空的。这不是新问题，是本来就坏。

---

## 七、要修的三件事（按阻塞顺序）

| 序 | 问题 | 影响 job | 修法 |
|---|---|---|---|
| 1 | `scripts/trading/.venv` 是 Linux venv，`python3.11 → /usr/bin/python3.11` 不存在，site-packages 全是 `*-x86_64-linux-gnu.so` | **9 个** `_venv_py` job | **必须 macOS 重建**，改软链救不了 |
| 2 | `hermes_scripts/*.sh` 等 **76 个文件**硬编码 `/vol1/1000/appdata/tsp` | **8 个** `_bash` job | 统一改走 `settings.data_dir` / `$TRADING_BASE` |
| 3 | `daily_1450` 第 2 段的 `cwd` + `market_scan.py` 依赖 `/vol1/.../etf_v7/common.py` | 1 个（T11） | 要么把 `build_calendar/_weighted_slope` 内联，要么摘掉这一段 |

另有 LGDB 掉线（`10.10.10.15:7899` Connection refused），影响两融/净值/板块等远端采集，
与本表无关但会叠加失败。
