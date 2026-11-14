# TSP 半年热窗 + AxData 冷读方案

> 日期：2026-11-13
> 用户决策：TSP 只保留近半年数据，半年前的在查看/回测时直接读 AxData 数据文件
> 目标：省磁盘 + AxData 成为唯一历史源

---

## 一、已验证的前提（实测，非推断）

| # | 前提 | 验证方式 | 结果 |
|---|---|---|---|
| 1 | AxData 历史分区不被重写 | `ls -lT` 看 mtime | ✅ 20250102~20261106 全是 Nov 8 一次写入，之后未变 |
| 2 | 共有标的数据一致 | 600519.SH 逐字段对比 | ✅ OHLCV+amount 全部 `max_abs = 0` |
| 3 | AxData 是 TSP 的超集 | 标的集合差 | ✅ TSP 有 AxData 无 = **0 只** |
| 4 | 共有标的行数 | 2026-06-10 对账 | ✅ 差 **0 行** |
| 5 | 历史读取只读安全 | 分区静态 | ✅ 无并发写 |

### AxData 多出的数据（1,563 只 / 376,501 行）
1,480 只 ETF + 49 只 52 开头 + 14 只 53 + 12 只 55 + 8 只股票。
**这是纯增量，不是冲突。**

---

## 二、技术障碍

### 列名不一致

| TSP | AxData | 差异 |
|---|---|---|
| `symbol` | `ts_code` | 改名 |
| `datetime` | `minute_time`（仅时间，日期在分区路径） | 需拼接 |
| `volume` | `vol` | 改名 |
| — | `vol_unit` | 多一列 |

### 危险点：软链接直接挂载会静默出错

TSP 的 DuckDB 视图用 `union_by_name=true`：

```sql
CREATE OR REPLACE VIEW kline_minute AS
  SELECT * FROM read_parquet('{data_dir}/kline_minute/**/*.parquet', union_by_name=true)
```

如果把 AxData 分区软链进 `kline_minute/`：
- `symbol` → 全 NULL
- `datetime` → 全 NULL
- `volume` → 全 NULL

**DuckDB 不报错，静默返回空值行。** 这是最坏情况——回测结果全错但不报警。

**所以软链接方案否决。**

---

## 三、选定方案：repository 冷数据兜底分支

### 改动点（唯一一处）

`backend/app/tickflow/repository.py` 的 `_minute_partition_path`（第 2470 行）：

```python
def _minute_partition_path(self, asset_type, trade_date, *, include_live=True):
    # 现状：本地 canonical → 本地 live → None
    base = self._minute_glob_for(asset_type).rsplit("/", 2)[0]
    files = partition_parquets(Path(base) / f"date={trade_date.isoformat()}")
    if files:
        return str(files[0])
    if include_live:
        ...
    return None

    # 新增：本地没有 → 查 AxData（仅历史，只读）
```

### 新增分支逻辑

```
1. 本地 canonical 有 → 用本地（热路径，4ms，不变）
2. 本地 live 有 → 用 live（盘中，不变）
3. 本地都没有 且 trade_date < (今天 - 180天) → 读 AxData parquet
4. 都没有 → None（保持现状）
```

### 列名映射

复用 `backend/app/plugins/axdata/mapping.py` 的 `minute_from_rows` / `to_datetime` / `norm_vol`（已存在，不重写）。

### 改动量估计

- `repository.py`：约 15-25 行（加一个兜底分支 + 一个私有方法）
- 新增 AxData 冷读辅助：约 40 行
- 测试：约 80 行

**不改 provider 数据流、不改写入路径、不改视图定义。**

---

## 四、与「官方优先」原则的冲突处理

用户原则：**官方优先，自研一律外挂（patch/插件/配置），冲突改外挂。**

本方案需要改 `repository.py`（官方核心），**与原则冲突**。

### 冲突原因
冷数据读取发生在 `repository` 层，官方没有留 hook，无法纯外挂实现。

### 缓解措施
1. **改动是纯增量**：只在「本地没有」时触发，不影响任何现有路径
2. **可配置开关**：加 `cold_source_enabled` 配置，默认关闭，出问题可关
3. **不删除官方逻辑**：原分支一行不动
4. **写进 `docs/` 备案**：记录改了什么、为什么改、上游 merge 时怎么处理

### 上游 merge 冲突预期
`_minute_partition_path` 是小函数，冲突好解。需在文档标注。

---

## 五、执行顺序

### 阶段 1：加冷读能力（不删任何数据）

| 步骤 | 内容 | 风险 |
|---|---|---|
| 1.1 | `repository.py` 加冷读兜底分支 | 低（纯增量） |
| 1.2 | 加配置开关 `cold_source_enabled`，默认 **false** | 无 |
| 1.3 | 测试：本地缺失日 → 能读 AxData 且字段正确 | 无 |
| 1.4 | 测试：本地存在日 → 仍走本地（不被抢） | 无 |
| 1.5 | 开启开关，跑回测验证结果与关闭时一致 | 中 |

**阶段 1 完成时，磁盘没变，但冷读能力已就绪并可验证。**

### 阶段 2：清理本地冷分区（验证通过后）

| 步骤 | 内容 | 风险 |
|---|---|---|
| 2.1 | 备份 `data/kline_minute/` 目录清单 | 无 |
| 2.2 | 删除 180 天以前的分区 | **高（不可逆）** |
| 2.3 | 验证：回测半年前区间，结果与删除前一致 | 高 |
| 2.4 | 观察 1 周无异常 | — |

**阶段 2 的删除必须人工确认，不由 agent 自动执行。**

### 阶段 3：扩展其他表（按需）

| 表 | 是否适用 | 说明 |
|---|---|---|
| `kline_minute` | ✅ | 主要目标，5.9G |
| `kline_etf_minute` | ✅ | 831M，同机制 |
| `kline_daily` | ⚠️ | 需确认 enriched 派生链依赖 |
| `kline_index_daily` | ✅ | 42M，量小收益低 |

---

## 六、验收标准

### 阶段 1
```
① 关闭开关：所有查询走本地，行为与改动前完全一致（全量测试基线对比）
② 开启开关 + 本地有数据：仍走本地（打点确认）
③ 开启开关 + 本地缺失：能读 AxData，OHLCV 逐字段与 AxData 源一致
④ 本地和 AxData 都缺失：返回空，不报错
⑤ 回测：同一策略、同一区间，开关开/关结果完全一致
```

### 阶段 2
```
① 删除前后，回测同一区间结果完全一致
② 查看半年前分时图正常
③ 磁盘实际释放量符合预期
```

---

## 七、风险清单

| # | 风险 | 严重度 | 缓解 |
|---|---|---|---|
| 1 | 改官方 `repository.py`，上游 merge 冲突 | 中 | 纯增量 + 文档备案 |
| 2 | 列名映射错 → 静默错误数据 | **高** | 逐字段对账测试（已有 max_abs=0 基准） |
| 3 | AxData 服务/文件不可达 | 中 | 明确报错，不静默返回空 |
| 4 | 复权口径漂移（`minute_adjust` 依赖本地因子） | **高** | 冷读帧需过 `_maybe_adjust_minute`，必须测 |
| 5 | 删除分区不可逆 | **高** | 人工确认 + 先备份清单 |
| 6 | AxData 只覆盖 2025-01-02 起 | 中 | 早于该日期的 TSP 本地数据**不能删**（需先确认 TSP 最早分区） |

### 风险 6 需先确认

TSP `kline_minute` 最早分区是 `2025-01-02`，AxData `minute` 也是 `2025-01-02` 起。
**两界对齐，没有更早数据**，所以删除是安全的。但需实测确认 TSP 是否真没有 2025-01-02 之前的分钟分区。

---

## 八、不做的事

- ❌ 软链接挂载 AxData 分区（列名不一致，静默出错）
- ❌ 改 provider 数据流
- ❌ 改写入路径
- ❌ 自动删除数据（必须人工确认）
- ❌ 动 `kline_daily_enriched`（依赖本地 daily）
