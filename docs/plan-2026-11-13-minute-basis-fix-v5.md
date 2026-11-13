# 分时口径混存修复方案 v5

> 基线 HEAD `393aa999`，日期 2026-11-13。
> 本文只出方案，不写代码、不改 `data/`。
> 前置事实直接采用：
> - `/tmp/minute_segments.json`：659 个相邻 close 跳变
> - `/tmp/minute_out_of_range.json`：163,081 根越界明细（48 只 / 113 分区）
> - `docs/analysis-2026-11-13-minute-basis-mixed-segments.md`
> - `docs/bug-2026-11-13-dirty-roots-688755.md`
> - `docs/decision-2026-11-13-intraday-price-basis.md`

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 三类能否用一个判据？ | **不能**。必须先做逐根三态分类，再按“整段 / 尾盘后缀 / 集合竞价根”三种形态归类 |
| 修复方向是什么？ | **错误根统一乘 `P_after(day)`**，不是除。`P_after` = 该日之后所有除权事件的乘积 = 当日原始价 / 当日前复权价 |
| A 类怎么修？ | 用**整段四列锚点**证明整段是同一比例 `k≈1/P`，且逐根检查没有任何原始根（`n_R==0`）；证明成立后整段乘 `P_after` |
| B 类边界怎么定？ | 不靠价格突变、不靠 volume。用日K `[low, high]` 包络逐根定性，取“第一根确定的前复权根”为边界；边界后不允许再出现原始根 |
| B 类判错会怎样？ | 设计目标是“宁可判晚漏改，不可判早改坏”。边界前 3 根 R、边界后 3 根 A、边界比值 3% 三重守卫；任一不满足整例跳过 |
| C 类怎么修？ | 只修 `09:30` / `13:00` 两根，按**时间**判定，不按 volume 判定；volume 只做异常告警 |
| 原子性怎么做？ | 不再逐文件 `.pending` + rename。整表 copy-on-write 到 staging 目录，校验通过后做**目录级 swap**；journal + 启动恢复保证要么全改要么不改 |
| 验收怎么过？ | `parity_rows.py diff --expect` 双向为空；行数/主键不变；迁移后重跑检测器零残留；5 个单案数值断言通过 |

### 0.1 必须先纠正的方向问题

任务书里 A/C 的“原始价 / 复权价”标签与盘上数值相反。以 `kline_daily`（原始价）为锚点实测：

| 案例 | 分钟存储值 | 日K原始区间 | `P_after` | 存储值 × `P_after` | 结论 |
|---|---:|---|---:|---:|---|
| 688657.SH 2026-01-21 15:00 | 40.76 | `[58.74, 60.87]` | 1.476216 | 60.18 | 分钟是前复权，需乘 |
| 688800.SH 2026-01-21 09:30 | 61.41 | `[85.67, 91.60]` | 1.403426 | 86.18 | 分钟是前复权，需乘 |
| 688755.SH 2026-01-21 09:30 | 31.86 | `[41.38, 42.04]` | 1.304736 | 41.57 | 该根是前复权，需乘 |
| 600262.SH 2026-07-16 14:46 | 13.34 | `[19.03, 19.74]` | 1.428571 | 19.06 | 尾盘根是前复权，需乘 |
| 001388.SZ 2026-07-16 14:57 | 22.33 | `[32.11, 35.68]` | 1.502001 | 33.54 | 尾盘根是前复权，需乘 |

因此本文不再使用“A 类是原始价 / C 类是未复权原始价”的标签，而统一用**存储值相对日K原始价的包络关系**定性。这样不会因为命名歧义把乘除方向写反。

> 关键：`kline_daily` 是原始价，`kline_daily_enriched` 是前复权价。
> `P_after(day) = kline_daily.close / kline_daily_enriched.close`（同日、同标的）。
> 这个恒等式既是因子方向的独立校验，也是验收判据。

---

## 1. 数据基线

| 项 | 值 |
|---|---:|
| 分区 | 449 |
| 总根数 | 559,609,863 |
| 硬越界命中 | 163,081 根 / 48 只 / 113 分区 |
| A 类 | 8 只 / 162,638 根 / 681 symbol·日（676 可修 + 5 残差） |
| B 类 | 39 只 / 265 根 / 39 symbol·日（38 可修 + 1 残差） |
| C 类 | 1 只（688755.SH）/ 178 根 / 89 symbol·日 |
| 合计预期变更 | **803 symbol·日**（809 命中 − 6 残差） |

> 681 = 95+93+93+93+90+88+71+58。
> 803 = 676 + 38 + 89。
> 检测器输出的 `expected_changes.csv` 行数必须等于 803；`residual_v5.csv` 必须恰好 6 行（5 个残缺 A 类日 + `689009.SH,2026-08-06`）；不等就停止迁移。

### 1.1 已知不可修残差（6 个 symbol·日）

#### 残差 1–5：A 类残缺日（分钟从 14:24/14:25 才开始）

| 标的 | 日期 | 根数 | 首根 |
|---|---|---:|---|
| 688697.SH | 2026-06-09 | 36 | 14:25 |
| 688720.SH | 2026-06-09 | 36 | 14:25 |
| 688788.SH | 2026-06-09 | 36 | 14:25 |
| 688800.SH | 2026-06-09 | 36 | 14:25 |
| 688800.SH | 2026-06-16 | 37 | 14:24 |

这 5 天只有下午最后 36–37 根，`spread` 被缺失前段放大到 1.03–1.08，整段锚点不可信。**不修**，记 residual。

#### 残差 6：689009.SH 2026-08-06

```
日K原始:      o=42.22 h=42.87 l=41.81 c=42.60
14:59 close:  42.62   （原始价，正常）
15:00 close:  30.21   （越界）
P_after:      1.029981
30.21 × 1.029981 = 31.12  ← 仍不在 [41.81, 42.87]
30.21 / 42.60 = 0.7092    ← 不是 1/P = 0.9709
```

这个值既不是原始价，也不是“原始价 × P_after”，无法由现有 `adj_factor` 解释。可能是源端 15:00 收盘竞价脏点或另一套折算，属**第三类数据缺陷**，本次不修，记入 residual。

> 它同时说明：不能把 `/tmp/minute_out_of_range.json` 的 163,081 根直接当成“全部可修”。必须先逐根定性，定性不通过就跳过。

---

## 2. 统一数学定义

对每个 `(symbol, day)`：

```text
D = (O, H, L, C)      # kline_daily 的原始 open/high/low/close
P = P_after(symbol, day)
  = ∏_{t > day} ex_factor(symbol, t)
  = total_factor(symbol) / cum_factor(symbol, day)

minute 行 i 的 close = c_i
```

其中：

- `cum_factor(symbol, day)` = 该日及之前所有 `ex_factor` 的乘积；
- `total_factor(symbol)` = 该标的所有 `ex_factor` 的乘积；
- `P_after` 为空积时取 1；
- `P_after` 的含义：**当日原始价 = 当日前复权价 × P_after**。

对 `open/high/low/close` 四列使用同一 `P`；`amount` 和 `volume` **不动**。

> 为什么 `amount` 不动：现有架构的事实层约定是“价格前复权、amount 原始”。
> `test_migration_mixed_basis_partitions` 已断言迁移只改价格、不改 amount。
> 迁移后 `amount / (volume × 100)` 应回到原始价附近，这是验收项之一。

---

## 3. 三类混存的检测判据

### 3.1 两阶段设计：5% 召回 + 0.5% 逐根定性 + 整段锚点

不能用一个阈值同时做“发现”和“定性”：

- **5% 硬越界**用于召回。低于 5% 的越界实测全是集合竞价快照噪声（0.1% 档命中 195 根 / 158 只）；
- **0.5% 包络**用于 B/C 的逐根定性。5% 太宽，无法区分“原始价”和“前复权价”；
- **整段四列锚点**用于 A。逐根包络在 A 上会被日内正常波动打断（681 天里 139 天有 `N` 根），必须用 `spread + kmean×P`；
- 只有同时满足“硬越界 + 因子显著 + 对应形态可定性”的 symbol·日才进入修复。

### 3.2 输入

对候选 `(symbol, day)`：

```text
m = 该分区内该 symbol 的分钟行，按 datetime 升序
D = kline_daily 当日原始 OHLC
P = P_after(symbol, day)
```

容差：

```text
eps = max(0.005 × C, 0.011)
```

理由：

- 日K和分钟价格都保留 2 位小数，0.5% 覆盖四舍五入；
- `0.011` 是低价股（1–2 元）的绝对下限，避免 `0.005 × 1.00 = 0.005` 小于一个价位；
- 不用 5%：5% 会把“前复权差 7%”误判成“原始价正常波动”。

### 3.3 逐根三态分类

```text
raw_ok_i = (L - eps <= c_i <= H + eps)
adj_ok_i = (L - eps <= c_i × P <= H + eps)
```

| 标签 | 条件 | 含义 |
|---|---|---|
| `R` | `raw_ok and not adj_ok` | 确定为原始价 |
| `A` | `adj_ok and not raw_ok` | 确定为前复权价，需乘 `P` |
| `U` | `raw_ok and adj_ok` | 两种解释都成立，**不可分辨** |
| `N` | `not raw_ok and not adj_ok` | 两种都不成立，数据噪声 |

### 3.4 三类判定表达式

记 `n = len(m)`，`n_R/n_A/n_U/n_N` 为各标签数量，`t_i` 为 `HH:MM`。

#### A 类：整段前复权

逐根包络在 A 类上**不可用**：日内正常波动会让分钟 close 短时越出日K `[low, high]` 的 0.5% 包络。
实测 681 个 A 类 symbol·日中，只有 542 个满足逐根 `n_A==n`，139 个（全在 688697.SH）存在 `N` 根。
因此 A 类必须用**整段锚点**，不能用逐根 A。

```text
n >= 100
and first_time <= "09:35"
and last_time >= "14:55"
and kmean = mean(mo/O, mh/H, ml/L, mc/C)
and spread = max(...) / min(...)
and spread < 1.015
and abs(kmean × P - 1) <= 0.025
and n_R == 0
and abs(P - 1) >= 0.02
```

说明：

- `mo/mh/ml/mc` = 整段分钟首根 open、最高 high、最低 low、末根 close；
- `first_time <= 09:35` 且 `last_time >= 14:55`：必须是完整交易日。实测 2026-06-09 有 5 个 symbol·日只有 36 根、从 14:25 开始，`spread` 被前段缺失放大到 1.03–1.08，不是口径问题；
- `kmean × P ≈ 1`：整段是同一比例 `1/P` 的前复权价，乘 `P` 后回到原始价；
- `spread < 1.015`：四列比例一致，排除“少数根脏点”和“分段混存”；
- `n_R == 0`：逐根包络只用来做**反证** —— 只要有一根确定的原始价（`raw_ok and not adj_ok`），就不是 A。实测 681 天全部 `n_R == 0`；
- **不再要求 `n_N == 0`**：`N` 只说明该根落在两个包络之外（日内正常波动或快照噪声），不构成“整段不是前复权”的反证。A 类判据靠 `spread + kmean×P`，不靠逐根 `N`；
- 实测 8 只样本的整段锚点：

| 标的 | `P` | `kmean` | `kmean×P` | `spread` |
|---|---:|---:|---:|---:|
| 688800.SH | 1.403426 | 0.710747 | 0.9975 | 1.0032 |
| 688662.SH | 1.303483 | 0.761838 | 0.9930 | 1.0007 |
| 688697.SH | 1.431034 | 0.686765 | 0.9828 | 1.0010 |
| 688720.SH | 1.401661 | 0.712979 | 0.9994 | 1.0002 |
| 688788.SH | 1.400000 | 0.714324 | 1.0001 | 1.0001 |
| 688786.SH | 1.205732 | 0.827020 | 0.9972 | 1.0005 |
| 688657.SH | 1.476216 | 0.674996 | 0.9964 | 1.0010 |
| 688678.SH | 1.404883 | 0.710135 | 0.9977 | 1.0004 |

688697 的 `|kmean×P - 1|` 在 2026-02 至 04 有 26 天落在 2.0%–2.4% 区间，所以容差取 2.5%。这是唯一需要放宽的标的；其余 7 只都在 0.3% 以内。

> 2.5% 不是“因子误差”。688697 的 `P` 与 `daily.close/enriched.close` 完全一致（1.431034），
> 偏差来自该股分钟末根 close 与日K close 的固有差异（分钟最后一根不等于收盘集合竞价定版价）。
> 因此 A 类修复后的验收标准是“落在日K `[low, high]` 的 2.5% 包络内”，不是“逐位等于日K close”。

#### B 类：尾盘连续后缀

```text
first_A = min{ i | label_i == A }
first_A 存在
and labels[first_A:] 中不含 R
and t_first_A >= "14:30"
and 1 <= n_A <= 30
and labels[first_A-3:first_A] 全部为 R
and labels[first_A:min(first_A+3, n)] 全部为 A
and abs((c_first_A / c_first_A-1) × P - 1) <= 0.03
```

说明：

- `first_A` 就是边界，不靠价格突变、不靠 volume；
- `labels[first_A:]` 不含 `R`：保证后缀没有“原始价”混入；
- `first_A` 是第一个 `A`，所以前缀不含 `A` 是定义本身，不作为额外守卫；
- 前 3 根 / 后 3 根守卫：防止单根误判把边界提前；
- 后缀不足 3 根时（如 15:00 单根），要求**所有可用后缀根**都是 `A`；不补造不存在的根；
- 若 `n < 4`（没有“前 3 根”），不按 B 处理，记 residual；实测 B 类每天 240+ 根，不会命中；
- **边界比值守卫**：`c_first_A / c_first_A-1 ≈ 1/P`。这一条只用于“确认边界”，不用于“寻找边界”。如果边界前一根其实是原始价、却被误标成 `A`，则 `c_first_A / c_first_A-1 ≈ 1`，乘 `P` 后约等于 `P`（1.3–1.5），守卫失败，整例跳过；
- `t_first_A >= 14:30`：实测 B 类最早 14:46，留 16 分钟安全边界；
- `n_A <= 30`：实测最大 15 根，超过 30 根不按 B 处理，避免把“半个下午都错”误判成尾盘。

#### C 类：集合竞价根

```text
auction_idx = { i | label_i == A }
auction_idx 非空
and 所有 i ∈ auction_idx 的 t_i ∈ {"09:30", "13:00"}
and 1 <= len(auction_idx) <= 2
and n_R >= 0.95 × n
and n_N == 0
and abs(P - 1) >= 0.02
```

额外数值守卫：

```text
若 09:30 在 auction_idx:
    |c_0930 × P - O| <= max(0.04 × O, 0.05)
若 13:00 在 auction_idx:
    |c_1300 × P - c_1130| <= max(0.01 × c_1130, 0.02)
```

说明：

- **按时间，不按 volume**。001388 的 09:30 volume=12175，688755 的 13:00 volume=0；volume 没有稳定规律；
- 09:30 用日K `open` 校验，容差 4%。实测 89 天里最大偏差 3.89%，1% 会误杀 13 天；
- 13:00 用 11:30 收盘校验，容差 1%。实测 89 天里最大偏差 0.73%，这是更强的锚；
- 两者都不通过才跳过；13:00 守卫优先（若 11:30 存在）；
- 超过 2 根或出现 `09:31` / `13:01` 的 `A` 根，不按 C 处理，记 `other` 并跳过。
- 若 11:30 不存在（半日市/停牌），13:00 守卫跳过，但 09:30 守卫仍必须通过。

#### other：跳过

不满足 A/B/C 任一表达式的 symbol·日，**一律不改**，写入 `residual_v5.csv`。

### 3.5 预期误报率与验证方法

| 类 | 预期命中 | 预期误报 | 误报率上限 | 验证方法 |
|---|---:|---:|---:|---|
| A | 676 symbol·日（681 命中 − 5 残缺日） | 0 | 1 / 676 = 0.15% | 逐日检查完整性、`spread<1.015`、`abs(kmean*P-1)<=2.5%`、`n_R==0`；与 `/tmp/minute_out_of_range.json` 的 8 只逐一比对 |
| B | 38 symbol·日（39 命中 − 1 残差） | 0 | 1 / 38 = 2.6% | 39 例全部人工复核；额外命中必须通过“前 3 根 R / 后 3 根 A / 边界比值”三重守卫；`689009` 判 `other` |
| C | 89 symbol·日 | 0 | 1 / 89 = 1.1% | 只允许 09:30/13:00；13:00 对 11:30 在 1% 内（实测最大 0.73%），09:30 对日K open 在 4% 内（实测最大 3.89%） |
| 合计 | 803 symbol·日 | 0 | 3 / 803 = 0.37% | 候选集与 48 只已知集合做双向 diff；任何额外命中必须人工解释，否则中止 |

补充验证：

- **不重跑 449 分区全扫**。候选集直接来自 `/tmp/minute_out_of_range.json` 的 48 只 / 113 分区；
- 已知 48 只中有 6 个 symbol·日定性失败（5 个残缺 A 类日 + 689009），必须落在 residual，不能被算进 expected；
- 误报验证只读 50 个随机“干净分区” + `minute_segments.json` 的 659 个跳变，确认检测器在干净分区上不产生候选；
- 659 个跳变中 `09:31` / `13:00` / `13:01` 的时间边界不得被误判为 C（C 只认 `09:30` 和 `13:00`，且必须 `n_R >= 0.95n`）。

---

## 4. 每类修复算法

### 4.1 A 类：整段乘，但先做整段锚点 + 反证

**不是** v4 的“末根锚点整段除”。v5 的顺序是：

1. 用整段四列算 `kmean/spread`；
2. 证明完整性、`spread < 1.015`、`|kmean×P-1| <= 0.025`；
3. 逐根反证 `n_R == 0`（没有一根确定的原始价）；
4. 才允许整段乘 `P`。

```text
if classify(m, D, P) == A:
    for row in m:
        row.open  *= P
        row.high  *= P
        row.low   *= P
        row.close *= P
    # amount / volume 不动
```

为什么可以整段乘：整段四列锚点证明“整段是同一比例 `1/P` 的前复权”，逐根反证证明“没有一根是原始价”。这不是 v4 的“末根单锚点”，而是四列 + 全段反证；也不是“逐根 A”，因为日内正常波动会产生 `N`，逐根 A 会漏掉 139 天。

### 4.2 B 类：边界由“第一根确定的前复权根”给出

```text
labels = classify_each_row(m, D, P)
first_A = first index where labels[i] == A

if not is_clean_suffix(labels, first_A):
    skip symbol·day

if abs((c_first_A / c_first_A_minus_1) * P - 1) > 0.03:
    skip symbol·day

for i in range(first_A, len(m)):
    if labels[i] == A:
        m[i].open  *= P
        m[i].high  *= P
        m[i].low   *= P
        m[i].close *= P
    elif labels[i] == U:
        # 不可分辨：不碰，记 residual
        residual.append((symbol, day, t_i, "ambiguous_suffix"))
    elif labels[i] == N:
        residual.append((symbol, day, t_i, "noise_suffix"))
```

**边界判定不是猜的**：

- 价格突变只用于解释现象，不作为判据；正常涨跌停也会突变；
- volume 没有稳定规律，不作为判据；
- 日K `[low, high]` 是当日全部成交的价格区间，分钟根落在区间外 >5% 是硬矛盾；
- `c_i × P` 落回区间、而 `c_i` 不落回区间，才判 `A`。

**边界守卫能排除绝大多数“判早”，但不是数学上的零风险**：

- 若某一根其实是原始价，它必然 `raw_ok`，标签为 `R` 或 `U`；
- `labels[first_A:]` 不允许出现 `R`，所以边界不可能跨过一根确定的原始根；
- 边界比值守卫 `c_first_A / c_first_A-1 ≈ 1/P` 能排除“边界前一根其实是原始价、却被误标成 `A`”的情况：此时相邻比值约为 1，乘 `P` 后约为 `P`，守卫必然失败；
- 若边界前一根是 `U`（不可分辨），它不会被乘，结果是漏改 1 根；
- 若边界后一根是 `U`，它也不会被乘，结果也是漏改 1 根；
- 若 `first_A` 判晚一根（真正边界在前一根），两根都是前复权价，相邻比值约为 1，边界比值守卫同样失败，整例跳过（漏改，不改坏）；
- 但仍有一种残余风险：`first_A` 本身是一根**数据噪声根**（既不 `raw_ok` 也不 `adj_ok` 本应是 `N`，却因浮点边界被标成 `A`），且相邻比值恰好接近 `1/P`。这种情况概率极低，但不能声称零风险；因此 B 类额外要求 39 例全部人工复核，任何守卫不通过的例子整例跳过。
- **结论**：设计目标是“宁可判晚漏改，不可判早改坏”；判早的残余风险由边界比值守卫 + 人工复核 + 整例跳过兜底，而不是靠概率假设。

### 4.3 C 类：只修集合竞价根

```text
for i in auction_idx:
    if labels[i] == A:
        m[i].open  *= P
        m[i].high  *= P
        m[i].low   *= P
        m[i].close *= P
```

只改 `09:30` / `13:00` 两根，不改 `09:31` / `13:01`。如果 13:00 不存在（半天市/停牌），只改 09:30。

### 4.4 判不准就跳过

以下任一条件成立，整个 symbol·日跳过，写入 `residual_v5.csv`，不进入 `expected_changes.csv`：

```text
- kline_daily 缺失，或 O/H/L/C 非正/非有限
- P 缺失、非有限、<= 0
- |P - 1| < 0.02
- 没有任何一根满足 5% 硬越界
- A 类不完整（首根晚于 09:35 / 末根早于 14:55），或 `spread >= 1.015`，或 `|kmean×P-1| > 0.025`，或 `n_R > 0`
- B 类后缀不纯（后缀含 R）
- B 类前 3 根不是全 R，或后 3 根不是全 A
- C 类 A 根不在 09:30/13:00，或数量 > 2
- C 类 13:00 对不上 11:30（>1%），或 13:00 不存在时 09:30 对不上日K open（>4%）
- 日K原始 close / 日K enriched close 与 P 的偏差 > 0.5%
```

最后一条是最强的独立校验：

```text
P_implied = kline_daily.close / kline_daily_enriched.close
abs(P / P_implied - 1) <= 0.005
```

如果因子表漏事件、重复事件、方向写反，这一条会直接拦下。

### 4.5 伪代码（完整）

```python
def repair_symbol_day(m, daily, p):
    if not valid_daily(daily) or not valid_factor(p):
        return skip("invalid_daily_or_factor")
    if abs(p - 1.0) < 0.02:
        return skip("factor_too_small")
    if not has_hard_hit(m, daily, 0.05):
        return skip("no_hard_hit")
    if not enriched_cross_check(daily, p, tol=0.005):
        return skip("enriched_factor_mismatch")

    labels = classify_rows(m, daily, p, eps=max(0.005 * daily.C, 0.011))
    n = len(labels)
    n_R, n_A, n_U, n_N = count(labels)

    # A: 整段四列锚点 + 反证
    kmean, spread = whole_day_anchor(m, daily)
    if (n >= 100
            and spread < 1.015
            and first_time(m) <= "09:35"
            and last_time(m) >= "14:55"
            and abs(kmean * p - 1) <= 0.025
            and n_R == 0
            and abs(p - 1) >= 0.02):
        for row in m:
            row.open, row.high, row.low, row.close = (
                row.open * p, row.high * p, row.low * p, row.close * p
            )
        return changed("A", all_rows=True)

    # B
    first_A = first_index(labels, "A")
    if first_A is not None:
        prefix, suffix = labels[:first_A], labels[first_A:]
        if (first_A >= 3
                and all(x != "R" for x in suffix)
                and time_at(m, first_A) >= "14:30"
                and 1 <= n_A <= 30
                and all(x == "R" for x in prefix[-3:])
                and all(x == "A" for x in suffix[:3])  # 不足 3 根时取全部
                and abs((m[first_A].close / m[first_A - 1].close) * p - 1) <= 0.03):
            for i in range(first_A, n):
                if labels[i] == "A":
                    m[i].open, m[i].high, m[i].low, m[i].close = (
                        m[i].open * p, m[i].high * p, m[i].low * p, m[i].close * p
                    )
                elif labels[i] in ("U", "N"):
                    residual.append((m[i].symbol, m[i].day, m[i].time, labels[i]))
            return changed("B", boundary=first_A)

    # C
    auction = [i for i, x in enumerate(labels) if x == "A"]
    if (auction
            and all(time_at(m, i) in ("09:30", "13:00") for i in auction)
            and len(auction) <= 2
            and n_R >= 0.95 * n
            and n_N == 0
            and abs(p - 1) >= 0.02):
        if c_auction_matches(m, daily, p, tol_1300=0.01, tol_0930=0.04):
            for i in auction:
                m[i].open, m[i].high, m[i].low, m[i].close = (
                    m[i].open * p, m[i].high * p, m[i].low * p, m[i].close * p
                )
            return changed("C", auction=auction)

    return skip("pattern_not_recognized")
```

---

## 5. 累计因子怎么取

### 5.1 方向

`adj_factor.ex_factor` 是**单次事件**的比值：

```text
ex_factor(t) = 除权日前收盘价 / 除权日参考价
```

要还原某日的前复权价，需要该日之后所有事件的乘积：

```text
P_after(day) = ∏_{t > day} ex_factor(t)
             = total_factor / cum_factor(day)
```

数值验证：

| 标的 | 日期 | `total` | `cum(day)` | `P_after` | 日K原始 close / enriched close |
|---|---|---:|---:|---:|---:|
| 688657.SH | 2026-01-21 | 2.227108 | 1.50866 | 1.476216 | 60.39 / 40.9086 = 1.476216 |
| 688755.SH | 2026-01-21 | 1.307592 | 1.002189 | 1.304736 | 41.87 / 32.0908 = 1.3047 |
| 001388.SZ | 2026-07-16 | 1.520682 | 1.012438 | 1.502001 | 33.78 / 22.49 ≈ 1.502 |

### 5.2 能否复用 `_load_factor_frames`

**能，直接复用。** 该函数已经返回：

- `fs`：`symbol, trade_date, cum`，按 `symbol` 升序、`cum = ex_factor.cum_prod().over("symbol")`；
- `total`：`symbol, total`，`total = fs.group_by("symbol").agg(cum.last())`。

它已经处理了：

- 因子表路径（股票 `adj_factor` / ETF `adj_factor_etf`）；
- 按 mtime 的内存缓存；
- 空表返回空帧；
- 重复键 `unique(subset=["symbol","trade_date"])`。

需要补的只是 `P_after`：

```python
def compute_p_after_pairs(df, data_dir, asset_type="stock"):
    fs, total = _load_factor_frames(Path(data_dir), asset_type)
    pairs = (
        df.select(
            pl.col("symbol"),
            pl.col("datetime").dt.date().alias("_d"),
        )
        .unique()
        .sort(["symbol", "_d"])
    )
    if fs.is_empty():
        return pairs.with_columns(pl.lit(1.0).alias("p_after"))
    return (
        pairs
        .join_asof(
            fs,
            left_on="_d",
            right_on="trade_date",
            by="symbol",
            strategy="backward",
            check_sortedness=False,
        )
        .join(total, on="symbol", how="left")
        .with_columns(
            (
                pl.col("total").fill_null(1.0)
                / pl.col("cum").fill_null(1.0)
            ).alias("p_after")
        )
        .select("symbol", "_d", "p_after")
    )
```

### 5.3 精确 SQL（DuckDB）

```sql
WITH f AS (
    SELECT
        symbol,
        trade_date,
        ex_factor,
        EXP(SUM(LN(ex_factor)) OVER (
            PARTITION BY symbol
            ORDER BY trade_date
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
        )) AS cum
    FROM adj_factor
    WHERE ex_factor IS NOT NULL AND ex_factor > 0
),
t AS (
    SELECT symbol, ARG_MAX(cum, trade_date) AS total
    FROM f
    GROUP BY symbol
)
SELECT
    m.symbol,
    m.date,
    COALESCE(t.total, 1.0) / COALESCE(f.cum, 1.0) AS p_after
FROM minute_days m
ASOF LEFT JOIN f
  ON m.symbol = f.symbol AND m.date >= f.trade_date
LEFT JOIN t ON t.symbol = m.symbol;
```

注意：

- 用 `ARG_MAX(cum, trade_date)` 或 `LAST(cum ORDER BY trade_date)`，**不要用 `MAX(cum)`**。ETF 的 `ex_factor` 可能小于 1，`cum` 不单调，`MAX` 会取错；
- `ex_factor <= 0` 或 `NULL` 必须过滤并记日志，不能静默当 1；
- 重复 `(symbol, trade_date)` 必须先 `unique(keep="last")`，否则同一事件乘两次。
- 上面的 `EXP(SUM(LN()))` 只是 SQL 表达；生产实现用 Polars 的 `cum_prod()`（与 `_load_factor_frames` 一致），避免 20+ 次事件后 `LN/EXP` 的浮点漂移。

### 5.4 因子校验

迁移前对每个候选 symbol·日做三项校验：

```text
1. P 有限且 > 0
2. |P - 1| >= 0.02
3. |P / (daily.close / enriched.close) - 1| <= 0.005
```

第 3 项不通过就跳过。它能把“因子表漏了 2026-07-17 的 1.502”这种错误直接暴露出来。

---

## 6. 迁移原子性

### 6.1 现有缺陷

当前 `migrate_minute_to_raw` 的写法是：

```text
读分区 → 写 part.parquet.tmp → rename 成 part.parquet → 删除 part-stream-*.parquet
```

中途失败会留下：

- 新 `part.parquet` + 旧 `part-stream-*.parquet` 并存 → 同一分区两种口径；
- 已改分区 + 未改分区并存 → 全表半迁移；
- `.raw_basis` 未落 → 读取按旧基准原样返回，但盘上已经半新半旧。

### 6.2 方案：整表 copy-on-write + 目录级 swap

不做逐文件 rename，做**整表 staging + 目录 swap**：

```text
data/kline_minute/                     # 现网
data/kline_minute.v5-staging-<ts>/     # 新表
data/kline_minute.v5-old-<ts>/         # 旧表备份
data/.minute_basis_v5/journal.json     # 事务日志
```

步骤：

1. **停写**：`launchctl bootout gui/$(id -u)/com.tickflow.tsp`，确认无写入进程；
2. **克隆**：
   - APFS：`cp -c -R data/kline_minute data/kline_minute.v5-staging-<ts>`（clonefile，几乎不占额外空间）；
   - 非 APFS：`rsync -a --link-dest=../kline_minute data/kline_minute/ data/kline_minute.v5-staging-<ts>/`（硬链接未改文件，改文件时写新 inode）；
3. **只改 staging 的 113 个候选分区**：每个分区读全部 `part*.parquet`，合并、去重、修复，写单个 `part.parquet`，删除该 staging 分区里的其他 `part*.parquet`；
   - 分区内只改 `(symbol, day)` 命中的行；未命中的 symbol 原样保留，避免“修 3 只、重写 5,000 只”；
   - 写盘前断言：未命中 symbol 的 OHLCV 逐行等于原值；命中 symbol 的行数不变；
4. **staging 自检**：行数、主键、检测器重跑、逐行数值断言；
5. **swap**：
   ```text
   rename(data/kline_minute, data/kline_minute.v5-old-<ts>)
   rename(data/kline_minute.v5-staging-<ts>, data/kline_minute)
   ```
   两次 rename 之间有一个极短窗口；因为服务已停，没有读者；
6. **落标记**：`data/kline_minute/.raw_basis` 用 `tmp + fsync + rename` 原子创建；
7. **验证**：跑 `parity_rows.py` + 检测器 + 单案；
8. **提交**：journal 写 `committed`，删除旧表备份（保留至少 7 天）。

### 6.3 失败回滚

journal 状态：

```text
prepared → staging_built → swapping → swapped → verified → committed
                                  ↘ failed → rolling_back → rolled_back
```

任一阶段失败：

```text
if 已 swap:
    rename(data/kline_minute, data/kline_minute.v5-failed-<ts>)
    rename(data/kline_minute.v5-old-<ts>, data/kline_minute)
删除 .raw_basis（如果已创建）
journal 写 rolled_back
```

启动时如果发现 journal 不是 `committed` / `rolled_back`，**先回滚再提供服务**；不能让半迁移表被读到。

### 6.4 分区文件枚举

必须用 `partition_parquets(part_dir)`（内部 `glob("part*.parquet")`），不能只认 `part.parquet`：

```text
part.parquet
part-stream-0.parquet
part-stream-1.parquet
...
```

staging 分区统一写成单个 `part.parquet`，其余 `part-stream-*.parquet` 在 staging 内删除。这样 swap 后每个分区只有一个文件，不会出现新旧文件并存。

合并规则：

```python
files = partition_parquets(part_dir)
df = pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
df = (
    df.sort(["symbol", "datetime"])
      .unique(subset=["symbol", "datetime"], keep="last")
)
```

写盘后断言：

```text
df.height == df.select(["symbol","datetime"]).n_unique()
```

### 6.5 并发与锁

- 迁移期间停服务，是最强保证；
- 若必须在线，迁移脚本持有 `data/.locks/minute_basis_v5.lock` 的 `flock`，并写 `.migrating`；
- 读路径看到 `.migrating` 时 fail-closed（返回 503 或读旧表），不能读 staging；
- `data/kline_minute_live` 是盘中增量层，不在本次迁移范围；迁移前确认它为空或已转正，否则 `.raw_basis` 会让 live 路径也走投影；
- 不碰 `kline_etf_minute`。ETF 有独立的 `adj_factor_etf` 和 383 只份额折算，必须另案；本次不创建 ETF 标记，避免共用 `.raw_basis` 把 ETF 再除一次。

---

## 7. 验收流程

### 7.1 前置

- 基线已存在：`.verify/baseline-kline_minute-20261113.json`（449 天 / 2,318,367 symbol·日 / 83 MB）；
- 若 `data/kline_minute` 在基线生成后又被写入（检查 mtime），先重新 snapshot；
- 停服务，确认 `data/kline_minute` 无写入。

### 7.2 生成迁移计划（只读）

```bash
./backend/.venv/bin/python scripts/ops/classify_minute_basis_v5.py \
    --data-dir data \
    --table kline_minute \
    --candidates /tmp/minute_out_of_range.json \
    --out /tmp/minute_basis_v5_plan.json \
    --expect-out /tmp/expected_v5.csv \
    --residual-out /tmp/residual_v5.csv
```

计划必须满足：

```text
A: 8 只 / 676 symbol·日 / 162,457 根
B: 38 只 / 38 symbol·日 / 264 根
C: 1 只 / 89 symbol·日 / 178 根
残差: 5 只 / 6 symbol·日 / 182 根（5 个残缺 A 类日 181 根 + 689009 1 根）
      其中 688800.SH 占 2 日（2026-06-09、2026-06-16），其余 3 只各 1 日
合计: 48 只 / 803 symbol·日 / 162,899 根
```

任何一项不等，停止，不进入迁移。

> 803 / 162,899 是“可修”口径；163,081 是“硬越界命中”口径。两者相差的 182 根就是 6 个残差 symbol·日。

### 7.3 staging 自检

在 `kline_minute.v5-staging-<ts>` 上：

- 行数与原表逐分区相等；
- `(symbol, datetime)` 无重复；
- 检测器重跑：A/B/C 候选为 0（residual 除外）；
- 逐行断言：`new_close == old_close × P`（容差 1e-9）；
- 5 个单案（断言“落在日K `[low, high]` 的 2.5% 包络内”，不是逐位等于 close）：
  - 688657.SH 2026-01-21：15:00 close 从 40.76 变为 ≈ 60.18，落在 `[58.74, 60.87]`；
  - 688755.SH 2026-01-21：09:30 从 31.86 变为 ≈ 41.57，13:00 从 32.11 变为 ≈ 41.90；
  - 001388.SZ 2026-07-16：14:57–15:00 从 22.33 变为 ≈ 33.54，落在 `[32.11, 35.68]`；
  - 600262.SH 2026-07-16：14:46 起从 13.34 变为 ≈ 19.06，落在 `[19.03, 19.74]`；
  - 600426.SH 2026-07-09：14:49 起从 18.40 变为 ≈ 24.50，落在 `[23.94, 25.08]`。

### 7.4 正式迁移 + 对拍

```bash
# 迁移（内部做 staging + swap + journal）
./backend/.venv/bin/python scripts/ops/migrate_minute_basis_v5.py \
    --data-dir data --table kline_minute \
    --plan /tmp/minute_basis_v5_plan.json \
    --apply

# 迁移后快照
./backend/.venv/bin/python scripts/ops/parity_rows.py snapshot \
    --data-dir data --table kline_minute \
    --out .verify/after-kline_minute-20261113-v5.json

# 双向对拍
./backend/.venv/bin/python scripts/ops/parity_rows.py diff \
    --before .verify/baseline-kline_minute-20261113.json \
    --after  .verify/after-kline_minute-20261113-v5.json \
    --expect /tmp/expected_v5.csv \
    --out    .verify/diff-kline_minute-20261113-v5.json
```

通过判据：

```text
ok == true
missing == []
unexpected == []
days_added == []
days_removed == []
changed_count == len(expected_v5.csv) == 803
```

> `parity_rows.py` 的摘要包含 `open/high/low/close/volume`。迁移只改 OHLC，volume 不变；
> 任何一个 volume 变化都会进 `unexpected`，这是有意的。

### 7.5 迁移后检测

```bash
./backend/.venv/bin/python scripts/ops/classify_minute_basis_v5.py \
    --data-dir data --table kline_minute \
    --assert-clean \
    --out /tmp/minute_basis_v5_post.json
```

通过判据：

```text
A/B/C 候选 == 0
硬越界根数 == 0（residual 中的已知跳过项除外）
除 residual 外，所有分钟 close 落在 kline_daily [low, high] 的 2.5% 包络内
```

### 7.6 API 验收

迁移只改存储。按 `docs/decision-2026-11-13-intraday-price-basis.md`，分时价格序列应返回**原始价**，读取不投影。因此：

```bash
curl -fsS "http://127.0.0.1:8888/api/kline/minute?symbol=688657.SH&date=2026-01-21" \
  | jq '.data[-1].close'
# 期望 ≈ 60.39（原始价），不是 40.9（前复权）
```

如果 `.raw_basis` 存在后 `apply_minute_adjustment` 仍把价格投影成前复权，API 会返回 40.9。这是读取层的问题，不是迁移失败：

- 按决策文档 §6 第 1 项，标记存在时应**不投影**（或增加显式 `price_basis="raw"`）；
- 该项必须与迁移同批上线，否则迁移在界面上不可见；
- 涨跌幅分母仍用 `kline_daily_enriched` 的 `ref_close`，不要改成原始昨收。

---

## 8. 风险清单

### 8.1 每类判错会改坏多少根

| 类 | 判错形态 | 影响根数 | 兜底 |
|---|---|---:|---|
| A | 把 B/C/other 误判成 A，整段乘 | 单日 240/241 根；全类最坏 162,457 根 | 完整性、`spread<1.015`、`abs(kmean*P-1)<=2.5%`、`n_R==0`、enriched 因子校验；任一不满足跳过 |
| B | 边界判早 1 根 | 1 根/例，38 例最多 38 根（若连续误判，最多 `n_A<=30` 根/例） | 后缀不含 R、前 3 根 R、后 3 根 A、边界比值 3%；不满足整例跳过 |
| B | 边界判晚 1 根 | 整例跳过，**0 根改坏**；最多漏改 1 根 | 边界比值守卫失败即整例跳过，记 residual；不追求“全修” |
| B | 整例误判（非 B 当 B） | 最多 30 根/例；全类 264 根 | `t>=14:30`、`n_A<=30`、5% 硬越界、逐行数值断言 |
| C | 把非竞价根当 C | 2 根/日，178 根 | 只认 09:30/13:00；13:00 对 11:30 在 1% 内、09:30 对日K open 在 4% 内；不通过跳过 |
| 因子 | 方向写反（用 cum 而非 total/cum） | 全部 162,899 根 | 单案数值断言（688657/688755/001388）+ enriched 交叉校验 |
| 因子 | 重复/漏事件 | 受影响 symbol·日全部根 | `unique` + `P_implied` 0.5% 校验 |
| 原子性 | swap 中断 | 全表不可用或半迁移 | staging + journal + 启动回滚；迁移期间停服务 |
| 读取层 | `.raw_basis` 触发二次投影 | 全部分时图显示前复权 | 按决策关闭价格投影；API 验收 |
| ETF | 共用 `.raw_basis` | 383 只 ETF 被再除一次 | 本次不碰 ETF；ETF 用独立标记/独立迁移 |

### 8.2 最坏情况

如果所有守卫同时失效，理论上限是 162,899 根被改错。但这不是“静默”的：

- 迁移前有 `expected_v5.csv`，迁移后有 `parity_rows.py` 双向对拍；
- 任何不在预期内的 symbol·日都会进 `unexpected`，迁移不会落 `.raw_basis`；
- staging 阶段还有逐行 `new_close == old_close × P` 断言；
- 即使进入正式表，目录 swap 前的旧表完整保留，可一条命令回滚。

### 8.3 明确不修的部分

- `anchor_classify.json` 里另外 3 只 A 类（688767 / 688772 / 688819）没有触发 5% 硬越界，本次不自动修，记 residual 待单独核查；
- B 类中 `U` / `N` 根不修，记 residual；
- `689009.SH 2026-08-06 15:00` 的 30.21 无法由 `P_after` 解释，不修，记 residual；
- 北交所 626 对 / 274 只的四列不一致不修（数据质量另案）；
- ETF 383 只 / 33,618 对不修（另案，独立因子表/独立标记）。

---

## 9. 工作量估计

| 文件 | 改动 | 估计行数 |
|---|---|---:|
| `backend/app/services/minute_adjust.py` | 新增 `compute_p_after_pairs`、`classify_rows`、`classify_symbol_day`、`repair_symbol_day`、`migrate_minute_basis_v5`；保留旧函数兼容 | +300 / -40 |
| `scripts/ops/classify_minute_basis_v5.py` | 新检测器：读 `/tmp/minute_out_of_range.json` 候选、逐分区定性、输出 plan/expect/residual | 300 |
| `scripts/ops/migrate_minute_basis_v5.py` | 新迁移 CLI：staging、目录 swap、journal、回滚、自检 | 350 |
| `backend/tests/test_minute_basis_v5.py` | A/B/C 合成用例、边界、歧义、因子方向、stream 文件、原子回滚、幂等 | 400 |
| `backend/app/services/minute_adjust.py` / `backend/app/api/kline.py` | 按决策关闭价格投影（显式 `price_basis="raw"` 或标记语义调整） | 50 |
| `docs/residual-2026-11-13-minute-basis-migration.md` | 更新 residual 清单与验收命令 | 80 |
| `docs/data-structure.md` | 补“分时存储原始价 + `P_after` 方向”说明 | 30 |
| **合计** | | **约 1,500 行**（生产 ~700，测试 ~400，文档/脚本 ~400） |

时间：

| 阶段 | 估计 |
|---|---:|
| 检测器 + 单案核对 | 0.5 天 |
| 迁移器 + 原子 swap | 1 天 |
| 测试（含合成 A/B/C、回滚） | 1 天 |
| staging 自检 + 全量对拍 + API 验收 | 0.5 天 |
| **合计** | **3 天左右**（不含 ETF 另案） |

---

## 10. 执行顺序（必须按序）

1. **冻结写入**：停 `com.tickflow.tsp`，确认无 `minute_pipeline` 写入；
2. **检测**：只读 113 个候选分区，输出 `plan/expect/residual`；
3. **硬校验**：A 8 只 / 676 日，B 38 只 / 38 日，C 1 只 / 89 日，合计 803 symbol·日；6 个残差必须在 residual；不等则停；
4. **staging**：copy-on-write 克隆，只改 113 个分区；
5. **staging 自检**：行数、主键、逐行数值、检测器零残留；
6. **swap**：目录级替换，保留旧表；
7. **对拍**：`parity_rows.py diff --expect` 双向为空；
8. **落标记**：`.raw_basis` 原子创建；
9. **API 验收**：分时返回原始价；涨跌幅分母仍是 `ref_close`；
10. **恢复服务**：`launchctl kickstart -k`，轮询 `/health`；
11. **观察 1 个交易日**：`minute_refresh` 不再报“未迁移 raw 基准”；
12. **清理**：确认无异常后删除 `kline_minute.v5-old-<ts>`（至少保留 7 天）。

回滚：

```bash
launchctl bootout gui/$(id -u)/com.tickflow.tsp
mv data/kline_minute data/kline_minute.v5-failed-$(date +%Y%m%d%H%M%S)
mv data/kline_minute.v5-old-<ts> data/kline_minute
rm -f data/kline_minute/.raw_basis
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.tickflow.tsp.plist
```

---

## 附录 A：阈值总表

| 参数 | 值 | 用途 | 理由 |
|---|---:|---|---|
| 硬越界 | 5% | 召回候选 | 与既有 163,081 判据一致；5% 以下实测全是竞价快照噪声 |
| 包络容差 | `max(0.5% × C, 0.011)` | B/C 逐根定性 | 覆盖 2 位小数舍入与低价股一个价位；A 不用逐根包络 |
| 因子显著 | `|P-1| >= 2%` | 防止无判别力 | 2% 以下两个包络重叠，换算误差与噪声不可分 |
| 因子交叉校验 | 0.5% | 防漏/重事件 | `P` vs `daily.close/enriched.close` |
| A 锚点一致性 | `spread < 1.015` 且 `|kmean×P-1| <= 2.5%` | 证明整段同一比例 | 688697 有 26 天在 2.0–2.4%，取 2.5%；其余 7 只 <0.3% |
| B 起始时间 | 14:30 | 限定尾盘 | 实测最早 14:46 |
| B 后缀长度 | 1–30 | 限定尾盘规模 | 实测最大 15 |
| C 根数 | 1–2 | 限定集合竞价 | 实测每天 2 根 |
| C 价格匹配 | 13:00 对 11:30: 1%；09:30 对 open: 4% | 主锚 + 次锚 | 13:00 实测最大 0.73%；09:30 实测最大 3.89%（开盘竞价与日K open 不完全同源） |

## 附录 B：单案验收值

| 标的 | 日期 | 位置 | 迁移前 | `P_after` | 迁移后期望 |
|---|---|---|---:|---:|---:|
| 688657.SH | 2026-01-21 | 15:00 close | 40.76 | 1.476216 | 60.18（日K close 60.39，差 0.35%） |
| 688800.SH | 2026-01-21 | 09:30 close | 61.41 | 1.403426 | 86.18（日K open 85.98，差 0.23%） |
| 688755.SH | 2026-01-21 | 09:30 close | 31.86 | 1.304736 | 41.57（日K open 41.85，差 0.67%） |
| 688755.SH | 2026-01-21 | 13:00 close | 32.11 | 1.304736 | 41.90（11:30 close 41.90，差 0） |
| 600262.SH | 2026-07-16 | 14:46 close | 13.34 | 1.428571 | 19.06（日K low 19.03，差 0.16%） |
| 600426.SH | 2026-07-09 | 14:49 close | 18.40 | 1.331523 | 24.50（日K low 23.94，差 2.3%，分钟末根未定版） |
| 001388.SZ | 2026-07-16 | 14:57 close | 22.33 | 1.502001 | 33.54（日K close 33.78，差 0.7%） |

> 允许 1%–2.5% 的尾差，因为分钟末根不一定等于日K收盘（集合竞价、未定版）。
> 验收断言用“落在日K `[low, high]` 的 2.5% 包络内”，不要求逐位等于日K close。
