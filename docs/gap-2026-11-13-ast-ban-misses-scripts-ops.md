# 阶段 2 覆盖缺口：AST 禁令未覆盖 `scripts/ops/`

> 生成：2026-11-13，基线 HEAD `0e0893ca`
> 性质：**实测缺口**。阶段 2 交付的 AST 禁令（`test_no_part_parquet_literals.py`）只扫
> `backend/app/`，`scripts/ops/` 完全没被覆盖 —— 而那里正是运维脚本的家。

---

## 事实

`backend/tests/test_no_part_parquet_literals.py` 第 54 行：

```python
APP_ROOT = Path(__file__).resolve().parents[1] / "app"
```

第 202 / 253 行：`APP_ROOT.rglob("*.py")` —— **扫描根就是 `backend/app`，不含 `scripts/`**。

而 `scripts/ops/` 下 14 个文件共 **32 处**硬编码 `part.parquet`：

| 文件 | 处数 | 危险性 |
|---|---:|---|
| `repair_minute_volume_unit.py` | 6 | 高：修分钟数据，读不到会静默跳过 |
| `backfill_etf_daily_from_eltdx.py` | 5 | 高：回补源，读不到会当无数据 |
| `backfill_etf_daily_from_tdx.py` | 3 | 高 |
| `repair_daily_partitions.py` | 3 | 高 |
| `repair_etf_daily_missing.py` | 3 | 高 |
| `backfill_ext_ref_close.py` | 2 | 高（本次 D 线尾巴） |
| `recompute_etf_enriched.py` | 2 | 高（任务 2 要用它） |
| `premarket_facts.py` | 2 | ✅ 已正确（见下） |
| `audit_etf_daily_coverage.py` | 1 | 中：审计脚本漏数 → 审计结论错 |
| `audit_ext_boundary.py` | 1 | 中 |
| `derive_instrument_status.py` | 1 | 中 |
| `repair_ext_boundary.py` | 1 | 中 |
| `sample_check_etf_fill.py` | 1 | 低 |
| `eltdx_gateway.py` | 1 | 文档串提及，非代码 |

## 为什么这很严重

仓库硬约束（`plan-v4` 附录 B）：

> **stream 命名**：上游首次写分区是 `part-stream-{i}.parquet`，第二次追加才合并成
> `part.parquet`。绝大多数交易日只同步一次，**永久停留在 stream 命名**。
> 所有读必须 glob `part*.parquet`。

即：**只认 `part.parquet` 的读点，在绝大多数交易日会读到"无数据"。**

而这些脚本全是**写数据的运维脚本**。它们读不到分区 → 判定「该日无数据」→ 跳过或重算 →
**要么漏修，要么用不完整基底覆盖**。`premarket_facts.py` 的注释已经把这个事故写清楚了：

> 只认 `part.parquet` 会把「当天只同步了一次」的交易日当成无数据, 盘前事实因此
> 静默少一天 (2026-11-09 实测就是这个原因)。

**同一个坑，`premarket_facts.py` 踩过并修了，其余 13 个文件还带着。**

## 正确的参考实现

`scripts/ops/premarket_facts.py:37 _partition_files()`：

```python
def _partition_files(day_dir):
    """单日分区内的数据文件（兼容 part.parquet 与上游流式落盘的 part-stream-*.parquet）。"""
    from pathlib import Path
    if not Path(day_dir).is_dir():
        return []
    return sorted(p for p in Path(day_dir).glob("part*.parquet") if p.is_file())
```

这是脚本层的最小实现。更好的做法是直接用 `app.services.table_reader.partition_parquets()`
（阶段 2 已交付），但**脚本是否允许 import app 包**要先确认（有些脚本设计成脱离 backend 跑）。

## 建议动作

1. **扩展 AST 禁令的扫描根**：`test_no_part_parquet_literals.py` 加 `SCRIPTS_ROOT = .../scripts`，
   带 `BASELINE_SCRIPTS = 32`（只许降）。这样新写的脚本不会再犯。
2. **逐个迁移 `scripts/ops/` 的读点**：优先 6 个「高危险」的（修数据的脚本读不到 = 静默漏修）。
3. **`eltdx_gateway.py` 的 1 处是文档串**，不计数。

**优先级建议**：第 1 步（加扫描根 + 基线）成本 30 分钟、零风险，应先做；
第 2 步逐文件迁移可穿插在数据线空档做。

**注意**：`recompute_etf_enriched.py` 是任务 2（ETF enriched 重算）要用的脚本，
它的 2 处硬编码必须在任务 2 执行**之前**修，否则重算会漏掉 stream 命名的分区。

## 复现

```bash
cd /Users/admin/projects/tsp
grep -c "part\.parquet" scripts/ops/*.py | grep -v ":0"
grep -n "APP_ROOT" backend/tests/test_no_part_parquet_literals.py
```
