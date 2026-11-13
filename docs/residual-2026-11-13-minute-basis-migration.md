# 分时口径迁移 · 已知残留清单

> 基线 HEAD `9136e1ce`。**不进 `known-gaps.yaml`**（那份喂 `data_integrity`/`daily_health`，
> 按方案附录 A 第 5 条，混入非覆盖类问题会污染数据健康检查）。
> 本文件是迁移执行时的**豁免清单**：这些 (symbol,date) 允许「预期该变但实际没变」。

---

## 为什么需要这份清单

分时口径迁移的验收用 `parity_rows.py diff --expect <白名单>`，双向校验：
- `missing`：预期变但没变 → 默认视为失败
- `unexpected`：变了但不在预期 → 默认视为失败

但有一类标的**判据会主动跳过**（判 `noise`），它们属于「已知修不好」，
必须提前声明为豁免，否则验收会永远报 `missing`。

---

## 残留类型 1：分区内口径混存（17 例）

**特征**：同一分区内，前段是原始价（kmean≈1.000）、末尾 1–6 根是复权价。
后段样本量太小（1–6 根），四列一致性判据无法定性 → 判 `noise` → 跳过。

| 日期 | 标的 | 跳变时刻 | ratio | 前段 | 后段根数 |
|---|---|---|---:|---|---:|
| 2025-09-03 | 300668.SZ | 15:00 | 1.2175 | noise | 1 |
| 2025-09-09 | 000948.SZ | 14:55 | 1.1160 | noise | 6 |
| 2025-12-10 | 000890.SZ | 15:00 | 1.1048 | noise | 1 |
| 2026-06-30 | 688623.SH | 14:55 | 0.6815 | raw | 6 |
| 2026-07-02 | 001301.SZ | 14:56 | 0.7063 | raw | 5 |
| 2026-07-06 | 001268.SZ | 14:57 | 0.7096 | raw | 4 |
| 2026-07-08 | 688557.SH | 14:55 | 0.6788 | raw | 6 |
| 2026-07-09 | 688651.SH | 14:55 | 0.7369 | raw | 6 |
| 2026-07-14 | 003018.SZ | 15:00 | 0.8311 | raw | 1 |
| **2026-07-16** | **001388.SZ** | 14:57 | **0.6610** | raw | 4 |
| 2026-07-16 | 301397.SZ | 15:00 | 0.7548 | raw | 1 |
| 2026-07-20 | 603303.SH | 15:00 | 1.1177 | noise | 1 |
| 2026-07-24 | 300806.SZ | 15:00 | 0.7148 | raw | 1 |
| 2026-07-27 | 301503.SZ | 15:00 | 0.7560 | raw | 1 |
| 2026-07-29 | 000990.SZ | 15:00 | 0.7148 | raw | 1 |
| 2026-08-04 | 301172.SZ | 15:00 | 0.7676 | raw | 1 |
| 2026-08-06 | 689009.SH | 15:00 | 0.7088 | raw | 1 |

**处置**：迁移时跳过，保持现状。**不猜、不硬修**。

**后续可选修法**（需单独评估，不在本次迁移范围）：
- 用 `adj_factor` 的 `ex_factor` 反推末尾几根的正确原始价（不依赖样本量）
- 前提：先验证「末尾几根的日期是否等于除权日」——若是，`ex_factor` 可直接换算
- **验证方法**：取 `001388.SZ` 2026-07-16，看 `22.33 × 1.5020 = 33.54`，
  与日K close 33.78 差 0.7%（可能是分钟末根未定版），需先确认精度是否可接受

---

## 残留类型 2：时间边界跳变（377 例）

**特征**：`09:31`（181 例）与 `13:00/13:01`（196 例）。
分钟首根与上一根之间跨了集合竞价/午休，close 自然跳变。

**处置**：**不是缺陷，不需要修**。判据脚本已按板块阈值过滤，这些不进迁移名单。

---

## 残留类型 3：北交所数据质量（626 对 / 274 只）

**特征**：`920xxx` 段分钟数据与日K四列不一致（spread ≥ 1.015），
例如 `920925.BJ 2025-11-21`：open/high/low 比值精确 =1.0000，只有 close=0.9675
（分钟末根缺失/未定版）。

**处置**：判 `noise` → 跳过。属**数据质量问题**，与口径无关，另案处理。

**已有登记**：`known-gaps.yaml` 的 `bj-minute-missing-2026-11-10`
（北交所分钟源不返回，属源端缺口）。本条与之不同：本项是**有数据但末根不准**。

---

## 残留类型 4：688 科创四列不一致（75 对 / 55 只）

**特征**：`688xxx` 但 spread ≥ 1.015，与真复权的 718 对（11 只，spread < 1.015）区分开。

**处置**：判 `noise` → 跳过。需单独查是否为分钟数据缺失（同类问题）。

---

## 验收命令（迁移时用）

```bash
cd /Users/admin/projects/tsp

# 1. 迁移前基线（必须先生成）
./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
    --data-dir data --table kline_minute --out .verify/baseline-kline_minute-<日期>.json

# 2. 迁移（不在本清单范围，由迁移脚本执行）

# 3. 迁移后快照
./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
    --data-dir data --table kline_minute --out .verify/after-kline_minute-<日期>.json

# 4. 行级验收（白名单 = 判据脚本产出的 718 对）
./backend/.venv/bin/python scripts/ops/parity_rows.py diff \
    --before .verify/baseline-kline_minute-<日期>.json \
    --after  .verify/after-kline_minute-<日期>.json \
    --expect /tmp/expected_718_pairs.csv \
    --out    .verify/diff-kline_minute-<日期>.json
```

**验收通过判据**：`ok: true`（`missing` 与 `unexpected` 都为空）。

**注意**：`--expect` 白名单必须是**判据脚本实际产出的**，不能手写。
手写清单与判据不一致时，`missing`/`unexpected` 会双双非空，但那反映的是清单错，不是数据错。

---

## 数据来源与复现

```bash
# 全量扫描（约 12 分钟）
./backend/.venv/bin/python scripts/ops/verify_minute_basis_segments.py \
    --data-dir data --table kline_minute --out /tmp/minute_segments.json

# 筛收盘段残留
./backend/.venv/bin/python -c "
import json
d=json.load(open('/tmp/minute_segments.json'))
for r in d['records']:
    if r['jump_time']>='14:55':
        print(r['date'], r['symbol'], r['jump_time'], r['ratio'],
              r.get('before_verdict'), r.get('before_kmean'), r.get('after_rows'))
"
```

详见 `docs/analysis-2026-11-13-minute-basis-mixed-segments.md`。
