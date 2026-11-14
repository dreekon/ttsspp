# plan.json 数据契约（T1 产出，T2/T3 消费）

T1 的 `--out` 输出必须符合本 schema。T2/T3 按此 schema 开发，不依赖 T1 实现细节。

## 顶层结构

```json
{
  "meta": {
    "generated_at": "2026-11-13T13:30:00",
    "data_dir": "data",
    "table": "kline_minute",
    "baseline_commit": "f7b6a385",
    "counts": {"A": 676, "B": 38, "C": 89, "residual": 6, "total_expected": 803}
  },
  "changes": [ <ChangeItem>, ... ],
  "residual": [ <ResidualItem>, ... ]
}
```

## ChangeItem（可修项）

```json
{
  "symbol": "688657.SH",
  "date": "2026-01-21",
  "class": "A",                  // "A" | "B" | "C"
  "p_after": 1.476216,
  "n_rows": 241,                 // 该 symbol·日 的【总根数】
  "n_candidate_hits": 241,       // 该 symbol·日 中触发 5% 硬越界的根数（plan §7.2 口径）
  "n_changed": 241,              // 实际要乘 P 的根数
  "kmean": 0.674996,             // A 类才有，其余为 null
  "spread": 1.0010,              // A 类才有
  "n_R": 0, "n_A": 241, "n_U": 0, "n_N": 0,
  "boundary_idx": null,          // B 类才有：first_A 的索引（0-based）
  "boundary_time": null,         // B 类才有：first_A 的 HH:MM
  "auction_times": []            // C 类才有：["09:30","13:00"]
}
```

### ⚠️ 三个行数字段的区别（2026-11-13 实测确认，务必区分）

| 字段 | 含义 | 实测例子（000915.SZ 2026-06-30, B 类） |
|---|---|---|
| `n_rows` | 该 symbol·日 的**总根数** | 241 |
| `n_candidate_hits` | 触发 5% 硬越界的**根数**（= plan §7.2 的 `264/178/182` 口径） | 5 |
| `n_changed` | **实际要乘 P** 的根数 | 5 |

**关键**：B/C 类里 `n_changed` 通常等于 `n_candidate_hits`，但**不等于** `n_rows`。
A 类里三者可能相等（整段全改），但**不要假设**——A 类若有 `U`/`N` 根未改，`n_changed < n_rows`。

**校验规则**（T2 必须按这个，不能用 `n_changed == n_rows` 以外的形式）：
```
n_changed <= n_candidate_hits <= n_rows
A 类：n_changed == n_rows          （整段全乘，含 N 根 —— 见下方说明）
B 类：n_changed == n_A
C 类：n_changed == n_A == len(auction_times)
```

**⚠️ A 类为什么连 N 根也乘（实测确认，别"优化"掉）**：
plan §3.4 明确「不再要求 `n_N == 0`」——`N` 只说明该根落在两个包络之外（日内正常波动或快照噪声），
不构成"整段不是前复权"的反证。A 类靠 `spread + kmean×P` 判整段同一比例，**一旦判定成立就整段乘 P**，
包括 N 根。实测 676 个 A 类项中 **139 项有 N 根**（如 688657.SH 2026-03-02 有 8 根 N），
但它们的 `n_changed` 全部等于 `n_rows`（整段改）。

**反面教材**：如果按 `n_changed == n_rows - n_U - n_N` 校验，这 139 项全部会被判非法而中止迁移。
这是错的——plan 的设计意图就是整段乘。

## ResidualItem（跳过项）

```json
{
  "symbol": "688697.SH",
  "date": "2026-06-09",
  "reason": "a_incomplete_first_too_late",   // 机器可读的原因码
  "detail": "首根 14:25 晚于 09:35",          // 人类可读说明
  "n_rows": 36
}
```

## 原因码枚举（residual.reason）

| 码 | 含义 |
|---|---|
| `invalid_daily` | kline_daily 缺失或 OHLC 非正/非有限 |
| `invalid_factor` | P 缺失/非有限/<=0 |
| `factor_too_small` | abs(P-1) < 0.02 |
| `no_hard_hit` | 无 5% 硬越界根 |
| `a_incomplete_first_too_late` | A 类首根晚于 09:35 |
| `a_incomplete_last_too_early` | A 类末根早于 14:55 |
| `a_spread_too_wide` | spread >= 1.015 |
| `a_kmean_mismatch` | abs(kmean*P-1) > 0.025 |
| `a_has_raw_row` | A 类 n_R > 0 |
| `b_suffix_has_raw` | B 类后缀含 R |
| `b_prefix_not_raw` | B 类前 3 根非全 R |
| `b_suffix_not_adj` | B 类后 3 根非全 A |
| `b_boundary_ratio_bad` | B 类边界比值守卫失败 |
| `c_bad_time` | C 类 A 根不在 09:30/13:00 |
| `c_too_many` | C 类 A 根数量 > 2 |
| `c_guard_failed` | C 类数值守卫失败 |
| `factor_cross_check_failed` | abs(P/P_implied-1) > 0.005 |
| `pattern_not_recognized` | 不满足 A/B/C 任一 |

## expected_v5.csv 格式

```csv
symbol,date,class,n_rows
688657.SH,2026-01-21,A,241
001388.SZ,2026-07-16,B,242
```

## residual_v5.csv 格式

```csv
symbol,date,reason,n_rows
688697.SH,2026-06-09,a_incomplete_first_too_late,36
689009.SH,2026-08-06,pattern_not_recognized,1
```

## 使用约定

- T2 读 `plan.json` 的 `changes[]` 执行修复，读 `residual[]` 跳过
- T3 用本 schema 构造合成 fixture 写测试
- T2/T3 **都不需要** T1 真的跑完，按此 schema 开发即可
