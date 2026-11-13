# 分时图口径决策（用户 2026-11-13 拍板）+ §1.7 落地纠正

> 基线 HEAD `31dbc174`。本文所有数字为 PM 实测，脚本见文末。
> 状态：**已决策，待实现**。

---

## 一、决策（用户拍板，不可再改）

| 项 | 决策 | 依据 |
|---|---|---|
| 分时**价格序列**（K线开高低收） | **原始价**，读取不投影 | 盘中看到的价必须能直接对应下单价，与同花顺/通达信一致 |
| 分时**涨跌幅分母** | **交易所除权参考价**（`ref_close`） | 除权日不能显示假暴跌；交易所公布口径 |
| 分时**涨跌停线基准** | **同上，除权参考价** | 除权日按原始昨收画线会画到错位置 |

**一句话**：价格走原始，比率走除权参考价。两件事，不是一个开关。

---

## 二、为什么 §1.7 的表述是错的

`plan-v4` §1.7 原文：

> - **原始价**：与交易软件一致，除权日有真实跳空。需要改昨收读 `kline_daily`。

**"改昨收读 `kline_daily`"会让除权日显示 −27% 假暴跌。** 实测证明：

### 001309.SZ 2026-10-13 除权（10送4派1.5）

`adj_factor` 表该事件行：
```
trade_date=2026-10-13  ex_factor=1.406573  dividend=1.5  bonus=0.4  prev_close=321.43
```

| 日期 | 原始价 `kline_daily` | 前复权价 `kline_daily_enriched` | ratio |
|---|---:|---:|---:|
| 2026-10-08 | 341.48 | 242.77 | 1.4066 |
| 2026-10-09 | 336.91 | 239.53 | 1.4066 |
| 2026-10-12 | **321.43** | **228.52** | 1.4066 |
| 2026-10-13 | **233.78** | 233.78 | 1.0000 |
| 2026-10-14 | 225.50 | 225.50 | 1.0000 |

除权日涨跌幅的三种分母：

| # | 分母 | 计算 | 结果 | 判定 |
|---|---|---|---:|---|
| ① | 原始昨收 321.43 | 233.78/321.43 − 1 | **−27.27%** | ❌ 假暴跌，会误触发跌停告警 |
| ② | 交易所除权参考价 228.52 | 233.78/228.52 − 1 | **+2.30%** | ✅ 交易所公布口径 |
| ③ | 前复权昨收 228.52 | 233.78/228.52 − 1 | +2.30% | ✅ 与②数值相同 |

**② 和 ③ 在除权日数值相等**——因为前复权昨收在数学上就等于交易所除权参考价。

验证：`ex_rights_ref_price(321.43, 1.5, 0.4, 0, 0) = 228.52`，
且 `321.43 / 228.52 = 1.406573` **与因子表的 `ex_factor` 完全吻合**。
（`core_rules.ref_price.ex_rights_ref_price` 是权威实现，half-up 2 位）

**非除权日**：`ratio = 1.0000`，原始价与前复权价完全相同，换不换分母都一样。
所以这个决策**只影响除权日那几天**，其余日子零影响。

---

## 三、连带影响：涨跌停线

`prev_close` 不只算涨跌幅，还是涨跌停线的基准：

```
backend/app/api/kline.py:1418   prev_close = _get_previous_closes(repo, symbol, [trade_date], asset_type).get(trade_date)
backend/app/api/kline.py:1415   price_limit = _get_price_limit_info(repo, symbol, trade_date, asset_type, stock_name)
frontend/src/components/EChartsIntraday.tsx:127
    const limits = limitLinesActive && isValidPrice(prevClose)
      ? getLimitPrices(prevClose, priceLimit, assetType) : undefined
```

若 `prev_close` 用原始昨收 321.43，除权日涨跌停线会画在
`321.43 × (1±10%) = 353.6 / 289.3`；
真实涨跌停是 `228.52 × (1±10%) = 251.4 / 205.7`。**整条带画错位置。**

**所以涨跌停线基准必须与涨跌幅分母同源（除权参考价），不能分开处理。**

---

## 四、方案引用的「正确先例」是不同场景

`plan-v4` §1.7 说：

> `services/sector_rotation.py` 已经选了**原始价**（`_prev_daily_close` 第 118 行读
> `kline_daily` 而非 enriched，带 ±30% 脏点剔除）。**这是代码库里已有的正确先例。**

实测 `sector_rotation.py:110 _prev_daily_close()`：

- 它算的是**板块轮动日内涨速**（`(分钟 close / prev_close − 1)`），供轮动强度排序用
- 第 183 行有兜底：`pl.coalesce(["_prev", "_first"])` —— 拿不到前收就用分钟首根 close 当基准
- 第 191 行 `filter(pl.col("_pct").abs() <= _PCT_PHYSICAL_BOUND + _PCT_BOUND_EPS)` —— ±30% 外当脏点剔除

**±30% 脏点剔除本身就是原始价口径的代价**：除权日必然撞上跳空，只能靠阈值扔掉。
这是"内部排序指标可以容忍少量丢弃"，**不是"用户看的图可以显示 −27%"**。

把它当分时图的先例是误读。分时图不能靠"扔掉 30% 外的数据"来兜底——那等于除权日不显示涨跌幅。

---

## 五、`get_daily_closes` 名不符实（真 bug，但与口径选择无关）

```python
# backend/app/tickflow/repository.py:2418
def get_daily_closes(self, asset_type, symbol, start, end) -> pl.DataFrame:
    """只取 [start, end] 内标的的 (date, close) —— 供计算前收盘价。"""
    ...
    df = self._scan_daily_symbol(symbol, start, end, ["date", "close"])

# backend/app/tickflow/repository.py:2726
def _scan_daily_symbol(self, symbol, start, end, columns):
    files = self._daily_partition_files(self._enriched_glob, start, end)   # ← enriched!
```

`_enriched_glob = data_dir / "kline_daily_enriched" / "**" / "*.parquet"`（第 601 行）。

**名字叫「日K收盘」，实际读 `kline_daily_enriched`（前复权）。** 调用方看名字以为拿原始价。

这个要修，但**修的是命名/文档，不是把口径改成原始价**。建议：
- 加显式参数 `basis: Literal["adjusted", "raw"] = "adjusted"`，`raw` 走 `kline_daily`
- 或改名 `get_enriched_closes` + 新增 `get_raw_daily_closes`
- **不要直接改 glob** —— 它被日K图等多处依赖"复权昨收"的行为，改了会全线回归

调用方只有 1 处：`backend/app/api/kline.py:448`。

---

## 六、实现清单（按此执行）

| # | 改动 | 文件 | 风险 |
|---|---|---|---|
| 1 | 标记存在时**不投影**（原样返回） | `services/minute_adjust.py` `apply_minute_adjustment` 调用点 | 低 |
| 2 | 涨跌幅分母 = 除权参考价 | `api/kline.py` `_get_previous_closes` 保持现状（已读 enriched）**但要加注释说明这是有意的** | 无（不改行为） |
| 3 | 涨跌停线基准同上 | 已同源，**无需改** | 无 |
| 4 | `get_daily_closes` 加 `basis` 参数 | `tickflow/repository.py` | 中（热路径） |
| 5 | 修 `.raw_basis` 标记（分表） | `services/minute_adjust.py` | 中 |
| 6 | 修迁移原子性（`.pending` → rename） | `services/minute_adjust.py` | 低 |

**注意第 2/3 项**：现有代码读 enriched 昨收，**恰好就是决策要的除权参考价**。
所以第 2、3 项**不需要改代码**，只需要加注释把这个"巧合"变成"有意设计"，
防止下一个人以为是 bug 顺手改成原始价。

---

## 七、复现脚本

```bash
cd /Users/admin/projects/tsp
./backend/.venv/bin/python /Users/admin/.hermes/cache/scratch/verify_exrights_001309.py
```

输出应含：
```
原始昨收 prev_close = 321.43
除权参考价 ex_rights_ref_price = 228.52
理论 ex_factor = prev/ref = 1.406573
表里 ex_factor            = 1.406573
① 原始昨收 321.43:            -27.27%   ← 假暴跌
② 交易所除权参考价 228.52:  +2.30%   ← 交易所公布口径（正确）
③ 前复权昨收 228.52:        +2.30%   ← enriched 口径
```
