# 交接：架构优化（阶段 0 收尾 → 阶段 1 起）（2026-11-12）

> 换会话先读 §0、§1、§4。上一份
> [`handoff-2026-11-07-v0.3.33.md`](archive/handoff-2026-11-07-v0.3.33.md) 已归档，状态过期，以本文和 `git log` 为准。
>
> 仓库：`/Users/admin/projects/tsp`　分支：`main`　`VERSION`：`v0.3.34`
> `HEAD`：`dafce4c5`（2026-11-11 15:13）　上游基线：`78def8bc`（tag `v0.3.34`）
> 整改依据：[`audit-2026-11-11-tsp-axdata.md`](../../audit-2026-11-11-tsp-axdata.md)（在 tsp 仓库**外**，与 `tsp/` 同级）

## 0. 一句话状态

**阶段 0 止血做完 7 / 8 项，阶段 1~5 一项未开始。** 11-10 那种「历史补不回来 →
今天也没跑」的整天断更不会复发了；但「同一口径有 3 份实现」「`app/` 下 94 处读点
各自拼 `part.parquet` 路径」这些**根因**一个都没动。

**最重要的前置动作**：工作区有 51 条未提交改动（23 改 + 23 删 + 5 新增，含阶段 0
全部代码和本文），`.git/index.lock` 从 11-11 20:05 僵到现在。**先提交，再动手。**

## 1. 开工前必做（5 分钟）

```bash
cd /Users/admin/projects/tsp
rm .git/index.lock          # 0 字节僵尸锁，无 git 进程持有（已确认）
git add -A && git status    # 确认 docs/ 的 23 个 D 与 docs/archive/ 的 23 个新文件被识别成 rename
                            # （archive/ 里另有 1 个 README.md 是纯新增，不算 rename）
git commit -m "feat(data): 阶段 0 止血 + 文档治理（历史修补后置/熔断/状态登记/读侧分区/known-gaps 截止日）"
```

**不要**把 `.perf-brief/` `.perf-review/` 一起提交 —— 那是 11-10 的一次性 codex 评审产物，
不是本仓库内容。建议加进 `.gitignore` 或直接删掉。

提交后立刻跑一遍基线，确认起点是绿的：

```bash
cd backend
PYTHONPATH=. /tmp/py312/bin/python -m pytest tests -q -x   # 见 §2 关于 venv
```

## 2. 环境（沙箱里只有这一条能跑）

`backend/.venv` **不可用**（macOS 符号链接 + Mach-O `.so`，Linux 沙箱里加载失败）。
用预建的 CPython 3.12.15 虚拟环境：

```bash
/tmp/py312/bin/python --version        # 3.12.15
cd /sessions/<session>/mnt/projects/tsp/backend && PYTHONPATH=. /tmp/py312/bin/python -m pytest tests/xxx.py -q
```

注意：**必须先 `cd backend` 再 `PYTHONPATH=.`**，否则 `ModuleNotFoundError: No module named 'app'`。
polars 1.44.2 / pytest 8.3.4 / duckdb / pyarrow / fastapi / apscheduler 都已装。

读 parquet 做核对时用 `duckdb` 或 `pyarrow`，两者都可用。**跨分区读 ext 表必须
`union_by_name=true`**（见 §5 的坑）。

## 3. 已完成，不要重做

| 项 | 落点 | 验收 |
|---|---|---|
| 0-1 历史修补后置 + try | `jobs/daily_pipeline.py:442` `repair_failures` | 失败只 WARN，不进 `stage_errors` |
| 0-2 连续失败熔断 | `services/pipeline_state.py:297` `RETRY_MAX_CONSECUTIVE_FAILURES=3` | 第 3 次后停手，`claim_escalation` 只推一次 |
| 0-2b 状态登记下沉 | `daily_pipeline.py:1019` 唯一调用点 | 4 条触发路径全覆盖；`_run_tracked` 的 `on_result` 钩子已删 |
| 0-4 分区首写漏读 | `pipeline_state.py:84/128/395` glob `part*.parquet` | **读侧修的**，没动 `kline_sync.py`（理由见 §6） |
| 0-6 `enriched_rows_for` | `pipeline_state.py:82` | 读失败返回 0 而非抛错（**与原方案不同**，故意的） |
| 0-7 known-gaps 截止日 | `services/known_gaps.py:72` `gap_effective_until` | 11 条登记只剩 1 条无上界（closed 状态） |
| P1-2 ETF 起点缺口驱动 | `daily_pipeline.py:189` `_etf_daily_sync_start` | 6 条测试在 `test_etf_daily_sync_start.py` |

文档侧同时完成：`upgrade_surface.py` 零 FAIL（补登记 6 个隐性分叉）、
23 份文档归档进 `docs/archive/`、两处事实错误修正。详见
[`secondary-development-changelog.md`](secondary-development-changelog.md) §48 / §49。

## 4. 没做的（按建议顺序）

### 4.1 先收阶段 0 尾巴（各 1~2 小时，独立可回滚）

**0-3 `_derive_bps` 没做除法** —— `plugins/axdata/provider.py:1215`，函数名叫
`_derive_bps`、docstring 写「bps = 最新价 / pb_mrq」，但实现直接
`return {symbol: norm_amount(row["pb_mrq"])}`。结果是 `financials/metrics.bps`
里装的是市净率，`pb_latest` 因子算的是 `close / pb` 而不是 `close / bps`。
**这是真错数，不是风格问题。** 修法：取最新价（`stock_valuations_fuyao` 同源里
应有 `close`/`last_price`，先实测确认字段名），做 `close / pb_mrq`，加
`test_axdata_bps.py` 对 `600519.SH` 交叉验证。

**0-5 `adj_factor_etf` 双写者** —— `etf_adj_factor_derive.py:299` 直接写
`data/adj_factor_etf/all.parquet`，`kline_sync.py:716` 的 `_merge_adj_factor_store`
也写同一个文件，两者去重方向相反。**注意**：`_merge_adj_factor_store` 在
`kline_sync.py` 里，而那是自 baseline 以来上游**唯一**改过的后端文件（见 §6）。
所以不要改它 —— 让 `etf_adj_factor_derive.py` 改成调用同一个 `_merge_adj_factor_store`
（只是调用，不改被调方），或者干脆把 derive 脚本限制成 dry-run + 人工复核。

### 4.2 然后进阶段 1（这是真正的地基，且完全不碰官方文件）

目标：**消除「契约靠复制传播」这个根因**。新建 `backend/app/core_rules/`
（无 `app.*` 依赖，插件也能导入），里面放 `schema.py` / `ref_price.py` /
`price_limits.py` / `units.py`。这是**新增目录**，不修改任何上游文件，
符合「不动上游」硬约束，风险最低、收益最大。

现状实测（三项都是「多份实现」）：

| 契约 | 现状 | 目标 |
|---|---|---|
| 分钟列清单 | **3 套**：`plugins/axdata/mapping.py:69` `MINUTE_OUT_COLS`（8 列，无 `source`）、`data_providers/minute_normalizer.py:15` `CANONICAL_MINUTE_COLS`（9 列）、`services/kline_sync.py:879` `_MINUTE_CANONICAL_COLUMNS`（9 列） | 1 套，都从 `core_rules.schema.MINUTE_COLS` 导入 |
| `ref_close` | **4 份**：`price_limits.py` 的 `exchange_ref_close` / `polars_exchange_ref_close` / `add_ref_close`，加 `scripts/ops/backfill_ext_ref_close.py:38` `with_ref_close` | 1 份 |
| 下游手工补 `source` | `minute_normalizer` 末尾 select + `intraday_persist.py:327` 两处补列 | 删掉（出口就该有） |

**关键判据**：删掉补列后 `test_minute_provider_stream.py` 必须**仍然通过**。
如果红了，说明出口真的在丢数据 —— 那才是要修的地方，不是补列。

### 4.3 阶段 2 是最大的一块，别低估

读路径收敛：`backend/app` 下仍有 **94 处 / 43 文件**写死 `"part.parquet"`，
分布是 `services/` 30 文件 63 处、`api/` 5 文件 11 处、`tickflow/` 1 文件 10 处、
其余 7 个文件 10 处。全仓 `.py`（含 scripts / tests）是 **512 处 / 182 文件**。

`partition_parquets` 只有 **6 个文件**在用（`app/` 里 5 个 + `tests/test_partition_stream_naming.py`），
覆盖率约 1.4%。目标是 `repository.read_table()` + CI 禁止字面量。
建议按表推进：`kline_daily`(12 模块) → `kline_daily_enriched`(8) →
`kline_minute`(6) → 其余。每迁一张表加一条对拍测试。

注意 `app/services/` 下**有 142 个 py 文件**，报告里「44 个 service」指的是真正读写
数据表的那些；动手前先按上表统计的实际字面量文件（30 个）排优先级，别按目录文件数估工。

### 4.4 阶段 3 / 4 / 5

阶段 3：`compute_readiness` 仍读 `result["universe_size"]` 自述值，
`minute_rows` 仍是合并后分区总行数（P1-3 放大约 9 倍）。
阶段 4：axdata `libs/axdata_core/axdata_core/sources/` 仍有 26 文件 / 15,199 行，
`adapters/` 127 文件 / 23,480 行。**执行顺序已改**：先做「口径归属盘点」
（逐个 source 问：这里算的是原始数据还是口径？该删的删），再按包拆分。
阶段 5：`schema_audit.py` 还没有 stream-only 分区检查（这是 0-4 残余风险的
唯一廉价护栏），日志聚合也没有。

## 5. 三个新发现的 ext 缺陷（独立于路线图，都还没修）

治理 ETF 文档时实测出来的，详见
[`etf-daily-gap-todo-2026-11-10.md`](etf-daily-gap-todo-2026-11-10.md) T6.1~T6.3：

| 事实 | 修法建议 |
|---|---|
| `kline_etf_daily_ext` 缺 508/180 **1,858 行 / 23 天**；ext 里存在的 2,098 行 `pre_close`/`pct_chg` **零 NULL** | 10-08~11-09 的 1,600 行是 T4 补进日K、ext 没跟上（axdata `daily` 也没有那 80 只）；要么接受并登记，要么找第二源 |
| 2026-10-22 / 10-23 / 11-02 **两张 ext 表整日没分区**，日K 有 7,738 / 7,742 / 7,748 行 | axdata `daily` 当天有全量行且 ext 列零 NULL，可直接 `export_day` 回补。**注意 `data_health._common_day(daily, ext)` 会退回上一个有 ext 的日子，健康检查看不见这个洞** |
| 2026-11-11 `kline_etf_daily_ext` 有 **76 行 `axdata:tdx`**、日K 无对应行 | 写侧加「与当日日K键重合」过滤（`axdata_daily_ext.rows_to_ext`），或把 `ext_symbol_boundary` 的 `right_only` 降级为 WARN |

第二条值得单独强调：`kline_daily_ext` 有 6,504 个分区、`kline_daily` 有 6,507 个，
**差的正好就是这 3 天**（无 ext-only 分区）。也就是说股票侧 ext 的整日缺口是一个
**已经闭合的、可枚举的集合**，补完这 3 天就归零。ETF 侧不是 —— 缺 2,348 个日期
（2004-03-22 起的大段早期历史 + 2014-01-15 前全部 + 上面这 3 天），那是另一件事，
别混在一起修。查空洞的命令：

```bash
cd /Users/admin/projects/tsp
python3 -c "
import pathlib
f=lambda t:{p.name[5:] for p in (pathlib.Path('data')/t).glob('date=*') if p.is_dir()}
print(sorted(f('kline_daily')-f('kline_daily_ext')))"
```

**踩过的坑**：`kline_*_daily_ext` 有**三代 schema**（13 / 16 / 17 列，
2026-10-26 加 `turnover`+`volume_hand`+`source`，10-29 加 `ref_close`）。
跨分区读必须 `union_by_name=true`，否则在 10-26 之前的分区上读 `turnover`
直接抛 `BinderException`。

## 6. 硬约束：不动上游功能与结构

用户 2026-11-11 明确表态「我倾向于不动官方功能，方便后续升级官方最新版本」。
判断顺序：**能不能在本地独占模块里等价实现？能 → 不改官方文件；不能 → 才改，
且必须登记进 `docs/upgrade-manifest.yaml` 的 `core_patches`。**

为什么这不是洁癖：自 baseline `78def8bc` 以来上游只改过 2 个文件，
其中 `backend/app/services/kline_sync.py` 是**唯一改过的后端文件**（加了
`scan_daily_parquet` 的 import），`git merge-tree` 显示全部冲突只有那一个 import 行。
在它上面打补丁 = 把升级时唯一的冲突变成两处，且落在写路径上。

**具体禁令**：

- 不为修 P0-2 去改 `kline_sync.py` 的写路径（已用读侧等价修复，见 §3 的 0-4）
- 不在上游文件上叠「顺手的小改」—— 这类隐性分叉最贵，清单说没事、合并时才发现
- 升级前先跑 `python3 scripts/ops/upgrade_surface.py`，**有 FAIL 不开始升级**
  （当前：72 个官方文件被改 / 66 个新增模块，全部已登记，输出 `OK`）

## 7. 文档地图（哪些该看、哪些已死）

**活文档**（`docs/` 根，会跟着代码改）：

- `data-structure.md` / `data-dictionary.md` —— 表结构与列契约
- `upgrade-manifest.yaml` + `upgrade-playbook.md` —— 升级冲突面
- `known-gaps.yaml` —— 已知缺口登记（`kind` 必填、必须有 `until` 或 `review_by`）
- `secondary-development-changelog.md` —— 二开台账，§48 是本轮阶段 0，§49 是文档治理
- `etf-daily-gap-todo-2026-11-10.md` / `etf-gap-execution-plan-2026-11-10.md` —— ETF 缺口（T6 已按实测重写）

**已归档**（`docs/archive/`，只作证据，不代表今天的状态）：23 份。
`docs/archive/README.md` 逐份写了「是什么 / 为什么归档」。
其中 `data-remediation-plan-2026-11-05.md` 的 `R3`/`§8.1`/`§8.2` 和
`data-architecture-todo-2026-11-07.md` 的 `D16` 仍被源码注释按章节号引用，
所以是**归档不是删除**，别清理掉。

**报告**在 tsp 仓库**外**：`/Users/admin/projects/audit-2026-11-11-tsp-axdata.md`（与 `tsp/`、`axdata/` 同级）。
§0.1 是实施状态，§0.2 是三个 ext 缺陷，§5 是路线图，§6 是 12 个可量化验收判据，
§7 是「明确不建议做的事」（7 条，值得先读，能省很多返工）。

## 8. 建议的第一个动作

不要急着写代码。先花 10 分钟确认三件事：

1. `git commit` 掉阶段 0（§1），让起点干净；
2. 跑 `upgrade_surface.py` 确认仍是 `OK`，跑一遍后端全量确认基线是绿的；
3. 读报告 §7「明确不建议做的事」—— 那 7 条是过去几轮返工换来的，尤其第 1 条
   （不要重写 `daily_pipeline.py`）和第 4 条（阶段 0 不要动 `MINUTE_OUT_COLS`）。

然后按 §4.1 → §4.2 的顺序走。0-3 是唯一一个「在错数」的未修项，优先它。
