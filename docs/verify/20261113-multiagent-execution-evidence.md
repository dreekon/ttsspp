# 验证证据 · 2026-11-13 多agent执行 plan-v4

> 基线 `9c979807` → HEAD `e7709802`
> 本文件记录**本轮**所有验证证据（PM 独立复核，非采信 agent 自报）。

---

## 一、交付物清单

| # | 交付物 | 类型 | 提交 | 验证方式 |
|---|---|---|---|---|
| 1 | 阶段 2 提交（table_reader + AST 禁令） | 42 文件 | `7a0f5481` | 定向回归 532 passed |
| 2 | 分时判据纠正 + 功能治理三张表 | docs | `0e0893ca` | 实测复现命令附文档内 |
| 3 | AST 禁令缺口（scripts/ops 未覆盖） | docs | `31dbc174` | grep 计数 |
| 4 | 分时口径决策（价格原始/分母除权参考） | docs+脚本 | `c2eb7c87` | 001309 实测三口径 |
| 5 | `parity_snapshot.py` + 15 tests | claude 交付 | `c2eb7c87` | PM 反向验证 **12/12** |
| 6 | `parity_rows.py`（行级对拍） | PM 自建 | `ff63e1f5` | PM 反向验证 **13/13** |
| 7 | 分区内混存实测结论 | docs | `0d559d95` | 449 分区全扫 |
| 8 | 两条尾巴（列序断言 + ref_close 测试） | claude 交付 | `9136e1ce` | PM 反向验证 **6/6**，119 passed |
| 9 | 迁移残留清单 | docs | `b3fac30a` | — |
| 10 | `.verify/` gitignore | chore | `e7709802` | git check-ignore 确认 |

---

## 二、核心验证：工具不是空壳

### 2.1 `parity_snapshot.py` 反向验证（12/12）

**为什么要反向验证**：一个永远返回「无差异」的工具也能让所有测试通过。
必须证明注入变化后它**真的会报**。

| 用例 | 结果 |
|---|---|
| 分区数=3 / 文件数=4（含 `part-stream-*.parquet`）/ 行数=31 | ✅ |
| 两次快照逐字节相同（md5 `ee4526bf...`） | ✅ |
| 行数变化 → 检出 + 退出码 1 | ✅ |
| `rows_changed` 含 `2026-01-02` before=10 after=12 | ✅ |
| 行数不变但值变 → `content_changed` 检出 | ✅ |
| `content_changed` 与 `rows_changed` 互斥（不重复报） | ✅ |
| 新增分区 → `partitions_added` 检出 | ✅ |
| 无变化 → 退出码 0 | ✅ |
| snapshot 不写 data 目录 | ✅ |

### 2.2 `parity_rows.py` 反向验证（13/13）

| 用例 | 结果 |
|---|---|
| 只改 1 只标的 1 天的 close → 检出恰好 1 个 | ✅ |
| 检出的正是 `["A.SH","2026-01-02"]`（不多不少） | ✅ |
| `--expect` 精确匹配 → `ok=True` + 退出码 0 | ✅ |
| `--expect` 少 1 对 → `unexpected` 恰含漏掉的 | ✅ |
| `--expect` 多 1 对 → `missing` 恰含那对 | ✅ |
| 无变化 → 退出码 0 | ✅ |
| snapshot 不写 data 目录 | ✅ |

### 2.3 真实规模验收演练（11/11）

用真实基线（449 天 / **2,318,367 symbol·日**）模拟迁移：

| 用例 | 结果 |
|---|---|
| 正确 expect（3 对）→ `ok=True`，检出恰好 3 个 | ✅ |
| 少 1 对 → `ok=False`，`unexpected` 恰含 `['000001.SZ','2025-01-02']` | ✅ |
| 多 1 对 → `ok=False`，`missing` 恰含 `['600000.SH','2025-01-02']` | ✅ |
| 真实基线自比 → 退出码 0 | ✅ |

### 2.4 列顺序断言反向验证（6/6）

**为什么要反向验证**：`assert X == X` 这种永真断言也能「测试通过」。

| 用例 | 结果 |
|---|---|
| 打乱 `amount`/`source` 顺序 → 抛 `RuntimeError` | ✅ |
| 错误信息含两侧实际值（可读差异） | ✅ |
| 正确顺序 → **不**抛（证明断言不是永假） | ✅ |
| 少一列 → 抛 `RuntimeError` | ✅ |
| 真实 `provider.py` 未被测试改动 | ✅ |

---

## 三、回归证据

| 范围 | 命令 | 结果 |
|---|---|---|
| 阶段 2 提交前 | 52 个改动模块相关测试 | **532 passed** |
| 全量改动后 | 52 个 + 新增 2 个测试文件 | **556 passed** |
| D 线专项 | 5 个测试文件 | **119 passed** |
| `upgrade_surface.py` | 官方改动面检查 | **OK**（77 处已登记） |

**注意**：`plan-v4` 附录 C 写的「应为 62 passed」是过时数字，实测 43（3 个新测试文件）。
本会话已把 15 + 9 = 24 条新测试加进来。

---

## 四、plan-v4 的 3 处硬伤（实测纠正）

### 4.1 §1.3 `high` 锚点判据失效

| 判据 | 需换算 | 实际性质 |
|---|---:|---|
| `\|k_high−1\| > 2%`（v4 原） | 1,606 对 / 514 只 | ❌ 含 888 对数据质量噪声 |
| 四列一致性 + 2% | **718 对 / 11 只** | ✅ 全 688 科创真复权 |

反例：`603922.SH 2026-06-29` 日K一字板 14.24，分钟 high 脏点 14.99 →
`k_high=1.0527` 被判「需换算」，会被除以 1.0527 **改坏 5%**。

### 4.2 分区内口径混存（v4 完全未覆盖）

`001388.SZ 2026-07-16`：前 238 根原始价 33.78，末 3 根复权价 22.33。
分区级锚点 `k = 22.33/33.78 = 0.6610`，整分区除之 →
**前 238 根变 51.11，改坏 51%**。

全库 17 例（收盘段），方向一致（前段原始/末尾 1–6 根复权），**17/17 无例外**。

**安全性质已验证**：四列一致性判据把这类判 `noise` → 跳过 → **不改坏**（fail-safe）。

### 4.3 §1.7 落地描述错

v4 说「改昨收读 `kline_daily` 原始收盘」。实测 `001309.SZ 2026-10-13`：

| 分母 | 除权日涨跌幅 | 判定 |
|---|---:|---|
| 原始昨收 321.43 | **−27.27%** | ❌ 假暴跌 |
| 除权参考价 228.52 | **+2.30%** | ✅ 交易所口径 |

`ex_rights_ref_price(321.43, 1.5, 0.4, 0, 0) = 228.52`，
`321.43/228.52 = 1.406573` 与因子表 `ex_factor` **完全吻合**。

**用户已拍板**：价格显示原始价 + 涨跌幅用除权参考价（= 同花顺口径）。

---

## 五、本轮发现但未修的问题

| # | 问题 | 文档 | 优先级 |
|---|---|---|---|
| 1 | AST 禁令只扫 `backend/app`，`scripts/ops/` 14 文件 32 处硬编码 `part.parquet` | `gap-2026-11-13-ast-ban-misses-scripts-ops.md` | **高**（任务 2 依赖） |
| 2 | `backfill_ext_ref_close._daily_partition` 硬编码 `part.parquet` | 同上 | 高 |
| 3 | `recompute_etf_enriched.py` 2 处硬编码（任务 2 要用） | 同上 | **高** |
| 4 | `get_daily_closes` 名不符实（读 enriched） | `decision-2026-11-13-intraday-price-basis.md` §5 | 中 |
| 5 | 分区内混存 17 例修不好 | `residual-2026-11-13-minute-basis-migration.md` | 中（记残留） |

---

## 六、未做的（明确声明）

1. **存量数据迁移**：一个分区文件都没改。等用户拍板执行窗口。
2. **ETF enriched 重算**：没跑。任务 2 的 `recompute_etf_enriched.py` 有硬编码 bug，先修才能跑。
3. **`scripts/ops/` 32 处硬编码迁移**：只记录，未改。
4. **功能线删死代码**：只出盘点表，未删任何文件。
5. **`kline_etf_minute` 的全量扫描**：只抽样 6 个分区确认 `km` 分布（0.167/0.2/0.25/0.333 等份额折算比例），未做全量。

---

## 七、复现命令汇总

```bash
cd /Users/admin/projects/tsp

# 反向验证（PM 自建，不入库）
./backend/.venv/bin/python /Users/admin/.hermes/cache/scratch/reverse_test_parity.py
./backend/.venv/bin/python /Users/admin/.hermes/cache/scratch/reverse_test_parity_rows.py
./backend/.venv/bin/python /Users/admin/.hermes/cache/scratch/reverse_test_D.py
./backend/.venv/bin/python /Users/admin/.hermes/cache/scratch/acceptance_drill.py

# 真实数据冒烟
./backend/.venv/bin/python scripts/ops/parity_snapshot.py snapshot \
    --data-dir data --table kline_minute --out /tmp/snap_a.json

# 基线快照（约 11 分钟 / 83.5MB，已 gitignore）
./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
    --data-dir data --table kline_minute --out .verify/baseline-kline_minute-20261113.json

# 全量回归
cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV .venv/bin/python \
    -m pytest tests/test_table_reader.py tests/test_no_part_parquet_literals.py \
    tests/test_partition_files_migration.py tests/test_parity_snapshot.py \
    tests/test_backfill_ext_ref_close.py -q

# 官方改动面
cd .. && ./backend/.venv/bin/python scripts/ops/upgrade_surface.py
```
