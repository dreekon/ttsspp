# ETF 日K 缺口治理 · 团队执行方案（2026-11-10）

配套：`docs/etf-daily-gap-todo-2026-11-10.md`（事实与待办）

本文是操作手册：谁做什么、怎么验证、什么条件下必须停。
所有步骤默认**只读或 dry-run**，写盘必须显式 `--apply` 且经人工批准。

## 0. 状态总览

| 项 | 状态 | 产物 |
| :--- | :--- | :--- |
| T1 聚合 amount 过滤 | 已改 | `backend/app/services/intraday_persist.py` |
| T2 累计额回退（真根因） | 已改 | `backend/app/services/gtimg_minute.py` |
| T3 只读覆盖审计 | 已建 | `scripts/ops/audit_etf_daily_coverage.py` |
| T4 补数脚本 | 已建，dry-run 通过 | `scripts/ops/backfill_etf_daily_from_tdx.py` |
| T4b 口径对拍 | 已建，实测 0 不一致 | `scripts/ops/verify_etf_gap_fill.py` |
| T4 实际写盘 | **已执行（2026-11-10 13:22 后）** | 1,085 行 / 36 个交易日，`source='tdx'` |
| T5 enriched 重算 | **已完成** | `kline_etf_enriched` 与 daily 行数一致（10-08: 2148 = 2148） |

> **2026-11-11 实测复核**（不是转述）：`kline_etf_daily` 在 2026-09-01~11-09 区间内
> `source == "tdx"` 的行共 **1,085 行 / 36 天**，与本文的补数计划逐行对上；
> 最近一次覆盖审计 `data/integrity_state/etf_coverage/after3.json`
> （2026-11-10 13:22 生成）`real_gap_rows = 0`，`totals` 只剩 `no_trade: 3784`。
> 也就是说第 8 步的验收标准「`real_gap` 从 1085 降到 0」**已经达成**，
> 本文后续章节保留为**复现手册**（下次再出现同类缺口照此执行），不再是待办。
>
> **2026-11-12 补正 —— 本文第 7 步有盲区**：第 7 步只重算 `kline_etf_enriched`，
> **没有覆盖 `kline_etf_daily_ext`**。实测 ext 侧 508/180 缺 **1,858 行 / 23 天**，
> 另有 2026-10-22 / 10-23 / 11-02 三天**整日没有 ext 分区**。
> 下次执行同类补数时，第 7 步之后必须加一步「ext 补齐 + 校验键重合」。
> 详见 `docs/etf-daily-gap-todo-2026-11-10.md` 的 T6.1~T6.3。

回归基线：`65 passed`（`test_etf_daily_aggregate` / `test_gtimg_minute_volume_unit` / `test_intraday_persist_etf` / `test_data_integrity`）。

## 1. 角色与职责

| 角色 | 职责 | 禁止 |
| :--- | :--- | :--- |
| 数据工程 | 跑审计、读报告、执行补数 | 不得跳过 dry-run 直接 `--apply` |
| 后端 | 代码变更、回归测试、enriched 重算 | 不得手工改 parquet |
| 值班 | 每日看审计报告、发现新缺口升级 | 不得自行补数 |

## 2. 第一步：验证修复（只读，随时可跑）

### 2.1 跑回归

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python -m pytest backend/tests/test_etf_daily_aggregate.py backend/tests/test_gtimg_minute_volume_unit.py backend/tests/test_intraday_persist_etf.py -q
```

通过标准：全绿。重点看四条新增用例：

- `test_aggregate_ignores_amount_of_zero_volume_rows`
- `test_aggregate_amount_matches_tdx_within_one_percent`
- `test_minute_amount_cumulative_rollback_is_zero_not_full_day`
- `test_minute_amount_cumulative_rollback_resets_baseline`

### 2.2 验证累计额修复对真实接口生效

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python -m pytest backend/tests/test_gtimg_minute_volume_unit.py -q -k rollback
```

人工核对真实接口（可选）：

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python -c "import sys; sys.path.insert(0,'backend'); from app.services import gtimg_minute as g; a=g.fetch_minute_amounts('562970.SH'); print({k:v for k,v in a.items() if k>='2026-11-10 11:28'})"
```

通过标准：

- 日志出现 `gtimg 累计额回退 562970.SH 1130: ... 该分钟额记 0`
- `11:30` 值为 `0.0`（修复前是 `32554913.0`）

### 2.3 验证聚合不再被幽灵行污染

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python -m pytest backend/tests/test_etf_daily_aggregate.py -q -k zero_volume
```

通过标准：`amount == 1000.0`（不是 `10001000.0`）。

## 3. 第二步：跑覆盖审计（只读）

```bash
cd /Users/admin/projects/tsp
mkdir -p data/integrity_state/etf_coverage
backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py --start 2026-09-01 --end 2026-11-09 --out data/integrity_state/etf_coverage/latest.json
```

耗时约 40s（TDX 分批查询）。输出示例：

```
日期          有     缺  真缺口  无成交  未验证  码段
2026-10-08  2064   168     84     80      4  161x1,162x1,166x2,180x23,508x57
合计: 真缺口 1085 行 / 无成交 3608 行 / 未验证 176 行
```

### 三态含义（必须理解，否则会误补）

| 状态 | 含义 | 动作 |
| :--- | :--- | :--- |
| `real_gap` | TDX 当日有 bar，TSP 没有 | **可补** |
| `no_trade` | TDX 当日也没有 bar | **禁止补**（无成交即无 bar） |
| `unverified` | TDX 查不到该标的 | 人工复核，不自动补 |

**本次最重要的认知修正**：TSP 自检的 `symbol_regression` 把"当天没成交"和"源端丢数"混报。实测 10 个 flag 日里 5 天是纯误报（09-10、09-24、10-19、10-29 及大部分 11-09）。

## 4. 第三步：补数 dry-run（只读）

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/backfill_etf_daily_from_tdx.py --coverage data/integrity_state/etf_coverage/latest.json
```

预期输出：

```
计划补入 1085 行 / 37 天 / 99 只
可补 1085 行；TDX 无数据 0 行；已有跳过 0 行
[dry-run] 未写盘。确认无误后加 --apply。
```

### dry-run 必查三项

1. `TDX 无数据` 必须为 0（否则 TDX 覆盖不足，停下来评估）
2. `已有跳过` 必须为 0（否则审计报告过期，重跑第 3 步）
3. 508/180 每天行数必须是 80（57+23），否则维表或白名单有问题

## 5. 第四步：口径对拍（只读，写盘前最后一道）

这一步验证"写进去的值和源端一致"。**不做就不能 apply。**

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/verify_etf_gap_fill.py --coverage data/integrity_state/etf_coverage/latest.json
```

通过标准（2026-11-10 实测已满足）：

```
总计 1085 行
  axdata 有: 106  (不一致 0)
  axdata 缺: 979  (预期：正是 LGDB 断供、TDX 要补的)
✅ 对拍通过：换算与 axdata 源表完全一致，可以 --apply
```

- **`不一致` 必须为 0** —— 证明 `volume=round()`、`amount=round(/1e4)*1e4` 换算正确
- `axdata 缺 979` 是预期的：那正是 LGDB 断供的 508/180，TDX 补的就是它
- 退出码非 0 时**禁止 apply**

### 已确认的取整规则（不要改）

| 项 | TDX | LGDB/axdata | 换算 |
| :--- | :--- | :--- | :--- |
| volume | 精确手数（37125.19） | 整数手（37125） | `round()` |
| amount | 精确元（7,040,993） | 万元整（7,040,000） | `round(/1e4)*1e4` |

> 曾怀疑"低额品种不取整"（TSP 有 11 只 511 货币 ETF 是精确值）。
> 核对 axdata 源表后确认：**源端一律万元取整**，TSP 那 11 只是更早的本地写入路径残留。补数按源端口径写，不跟随本地脏值。

## 6. 第五步：写盘（需批准）

前置条件（全部满足才能执行）：

- [ ] 第 2 步回归全绿
- [ ] 第 3 步审计无异常
- [ ] 第 4 步 dry-run 三项检查通过
- [ ] 第 5 步对拍退出码 0
- [ ] 已确认当前非盘中（避免与 `intraday_persist` 争写）
- [ ] 已确认 TSP 服务不在管道窗口（见下）

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/backfill_etf_daily_from_tdx.py --coverage data/integrity_state/etf_coverage/latest.json --apply
```

脚本行为：

1. 备份受影响分区到 `data/integrity_backups/etf-gap-tdx-<时间戳>/`
2. 调 `write_into(..., keep_symbols=维表, fill_columns={"source":"tdx"})`
3. 只增不改（已存在的 `(symbol,date)` 一律跳过）

### 并发写风险（必读）

TSP repository **没有跨进程 flock**，只有进程内 `_write_lock`。若 `com.tickflow.tsp` 正在跑盘后管道，两边同时写同一分区会竞态。

```bash
launchctl print gui/$(id -u)/com.tickflow.tsp | grep -E "state|pid"
```

### 回滚

```bash
cd /Users/admin/projects/tsp
BACKUP=data/integrity_backups/etf-gap-tdx-<时间戳>
for d in $(ls "$BACKUP/kline_etf_daily"); do cp "$BACKUP/kline_etf_daily/$d/part.parquet" "data/kline_etf_daily/$d/part.parquet"; done
```

## 7. 第六步：重算 enriched（必做，否则页面仍缺）

`/api/kline/daily` 对 ETF 读的是 `kline_etf_enriched`，不是 `kline_etf_daily`。只补 daily 会导致"数据补了但页面还是空"。

见 `scripts/ops/recompute_etf_enriched.py`（第 7 步专用，默认 dry-run）：

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/recompute_etf_enriched.py --dates 2026-10-08 2026-10-27
backend/.venv/bin/python scripts/ops/recompute_etf_enriched.py --dates 2026-10-08 2026-10-27 --apply
```

通过标准：每天 >= 2080 只，且 508/180 各有 80 只。

### 7.1 补齐 `kline_etf_daily_ext`（2026-11-12 新增，之前漏了）

`kline_etf_enriched` 只是行情聚合，**不含 ext 字段**。ext 是另一张表、另一个写入方
（`axdata_daily_ext.export_day` 或 `lgdb_daily_ext_backfill`），补完日K 不会自动补它。

补完日K 后必须核对键重合：

```python
# 只读校验：ext 里有没有整行缺
import duckdb
c = duckdb.connect()
for d in ("2026-10-08", "2026-10-27", "2026-11-05", "2026-11-06", "2026-11-09"):
    q = f"""
    with d as (select distinct symbol from read_parquet('data/kline_etf_daily/date={d}/*.parquet')),
         e as (select distinct symbol from read_parquet('data/kline_etf_daily_ext/date={d}/*.parquet', union_by_name=true))
    select count(*) from d where d.symbol not in (select symbol from e)
    """
    print(d, c.execute(q).fetchone()[0])
```

通过标准：每天都是 `0`。当前（2026-11-12）实测：10-08 缺 80、10-27 缺 80、
11-05 / 11-06 / 11-09 各缺 80 —— **T4 补进去的 508/180 在 ext 里一行都没有**。

三个必须一起处理的已知形态（细节见 todo 文档 T6.1~T6.3）：

| 形态 | 表现 | 处置 |
| :--- | :--- | :--- |
| 整行缺 | 日K 有、ext 无 | LGDB 源端没有这批品种，**不要用昨收伪造**；要么接受并登记，要么找第二源 |
| 整日缺分区 | 10-22 / 10-23 / 11-02 两张 ext 表都没目录 | axdata `daily` 当天有全量行，可直接 `export_day` 回补 |
| 越界行 | ext 有 `axdata:tdx` 行、日K 没有 | 写侧应加「必须与当日日K键重合」的过滤，否则 `ext_symbol_boundary` 永远判红 |

## 8. 第七步：验收

### 8.1 覆盖验收

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py --start 2026-09-01 --end 2026-11-09 --out data/integrity_state/etf_coverage/after.json
```

通过标准：`real_gap` 从 1085 降到 **0**（`no_trade` 与 `unverified` 不变，它们是正确状态）。

### 8.2 三表一致性

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python -m pytest backend/tests/test_etf_daily_aggregate.py -q
backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py --start 2026-10-01 --end 2026-10-31 --no-tdx
```

人工核对 `daily-only` 应为 0（用第 8.3 的抽样脚本一并看）。

### 8.3 抽样对拍

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/verify_etf_gap_fill.py --coverage data/integrity_state/etf_coverage/after.json
```

补完后 `real_gap` 为空，该脚本会打印"无需对拍"。此时改用抽样：

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/sample_check_etf_fill.py --symbols 508001.SH 180102.SZ 508017.SH --dates 2026-10-08 2026-10-15 2026-10-27
```

通过标准：OHLC 完全一致，`vol` 一致，`amount` 一致。

## 9. 第八步：纳入日常（防复发）

### 9.1 每日审计

挂到盘后，只读、失败不阻断：

```bash
cd /Users/admin/projects/tsp
backend/.venv/bin/python scripts/ops/audit_etf_daily_coverage.py --days 5 --out data/integrity_state/etf_coverage/$(date +%Y%m%d).json
```

告警口径：只看 `real_gap > 0`。`no_trade` / `unverified` 不进告警。

### 9.2 监控指标

| 指标 | 阈值 | 动作 |
| :--- | :--- | :--- |
| 当日 `real_gap` | > 0 | 次日上午补数 |
| 单只连续 3 日 `real_gap` | 触发 | 升级，可能是源端缺口扩散 |
| `unverified` 新增 | 触发 | 人工确认是否新上市 |

### 9.3 待决策项（需用户定调）

- **D07 红线**：canonical 目前只允许 LGDB 权威行。补 TDX 行需放宽为"LGDB 优先，缺失时允许 TDX，必须打 `source='tdx'`"。
- **`gtimg_agg` 是否继续进 canonical**：`_promote_live_only_rows`（`index_sync.py:718`）每天把 live 独有品种并入 canonical，与 D07 冲突。
- **`etf_minute_sync_enabled`**：当前 `False`，导致 `kline_etf_minute` canonical 停在 11-06。打开需评估每日约 2000 只的拉取成本。

## 10. 本次不做（明确排除）

| 项 | 原因 |
| :--- | :--- |
| 重算 10-23~11-09 已发布分区的脏金额 | 改写已发布数据风险高，需单独方案 |
| 补 3608 行 `no_trade` | 无成交即无 bar，补了是造假 |
| 用分钟聚合补日K | open 取不到 09:25 竞价，会差一分钱 |
| 引入 eltdx | axdata 内置 TDX 即其继任实现，重复建设 |
| 修 `kline_etf_daily_ext` 的 NULL | TDX 无这些字段，补不到就留空 |

## 11. 时间线建议

| 阶段 | 内容 | 耗时 | 阻塞 |
| :--- | :--- | :--- | :--- |
| D0 | 验证修复（第 2 步） | 5 min | 无 |
| D0 | 跑审计（第 3 步） | 1 min | 无 |
| D1 | dry-run + 对拍（第 4、5 步） | 10 min | 无 |
| D1 | 等批准 | — | 用户 |
| D2 | 写盘（第 6 步） | 2 min | 非盘中 + 批准 |
| D2 | 重算 enriched（第 7 步） | 5 min | 写盘完成 |
| D2 | 验收（第 8 步） | 5 min | — |
| D3 | 纳入日常（第 9 步） | 30 min | 代码评审 |
