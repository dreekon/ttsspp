# 功能治理线 · 三张盘点表（只读）

> 生成：2026-11-13，基线 HEAD `7a0f5481`
> 性质：**只读盘点，未改任何代码**。本文件是认知产物，不是改动清单。
> 数据来源全部为实测（命令写在每表下方），不引用方案文档的转述数字。

---

## 表 1 · 死代码清单（`services/lgdb_*.py`）

判据：`app/` 内零 import **且** `scripts/` 零引用 → 可删候选；
有 `tests/` 引用的一律标「需人工确认」（**测试全绿但功能已死**是最危险的组合）。

| 文件 | 行数 | app 引用 | scripts 引用 | tests 引用 | 判定 |
|---|---:|---:|---:|---:|---|
| `lgdb_clean_ext_tables.py` | 112 | 0 | 0 | 0 | ✅ **可删** |
| `lgdb_finalize_pct.py` | 152 | 0 | 0 | 0 | ✅ **可删** |
| `lgdb_rebuild_ext_split.py` | 200 | 0 | 0 | 0 | ✅ **可删** |
| `lgdb_recalc_preclose.py` | 246 | 0 | 0 | 0 | ✅ **可删** |
| `lgdb_trim_ext_columns.py` | 92 | 0 | 0 | 0 | ✅ **可删** |
| `lgdb_adj_factor_backfill.py` | 210 | 0 | 0 | 1 | ⚠️ 需人工确认 |
| `lgdb_backfill_lof_minute.py` | 249 | 0 | 0 | 1 | ⚠️ 需人工确认 |
| `lgdb_daily_ohlcv_backfill.py` | 285 | 0 | 0 | 1 | ⚠️ 需人工确认 |
| `lgdb_minute_backfill.py` | 296 | 0 | 0 | 1 | ⚠️ 需人工确认 |
| `lgdb_quality_audit.py` | 380 | 0 | 0 | 1 | ⚠️ 需人工确认 |
| `lgdb_backfill_lof_etf.py` | 533 | 0 | **2** | 4 | ⛔ **不能删**（`write_into` 被运维脚本引用） |
| `lgdb_daily_ext_backfill.py` | 680 | 3 | 2 | 6 | 活 |
| `lgdb_date_index.py` | 260 | 3 | 0 | 2 | 活 |
| `lgdb_endpoint.py` | 31 | 10 | 1 | 1 | 活 |
| `lgdb_ext_backfill_mp.py` | 227 | 1 | 0 | 0 | 活 |
| `lgdb_fetch.py` | 124 | 3 | 0 | 2 | 活 |
| **合计** | **4,077** | | | | |

**结论与方案一致**：11 文件零 app import，合计 **2,755 行**（112+152+200+246+92+210+249+285+296+380+533 = 2,755）。
其中 **5 个文件 802 行零引用可删**；**5 个文件 1,420 行有测试但功能已死**（需人工确认）；**1 个 533 行不能删**。

复现命令：
```bash
for f in backend/app/services/lgdb_*.py; do m=$(basename $f .py); \
  n=$(grep -rl "$m" --include=*.py backend/app/ | grep -v "services/$m.py" | wc -l); \
  s=$(grep -rl "$m" --include=*.py scripts/ | wc -l); \
  t=$(grep -rl "$m" --include=*.py backend/tests/ | wc -l); \
  echo "$m app=$n scripts=$s tests=$t $(wc -l < $f)"; done
```

---

## 表 2 · 重复实现清单

### 2.1 `resolve_data_dir` —— 13 份实现，3 种语义

| 语义 | 实现数 | 文件 |
|---|---:|---|
| 走 `settings.data_dir`，找不到 `raise SystemExit` | 5 | `lgdb_minute_backfill` / `lgdb_daily_ohlcv_backfill` / `lgdb_daily_ext_backfill` / `remove_etf_from_daily` / + |
| 只向上找 `up/"data"`，找不到 `raise SystemExit` | 6 | `lgdb_recalc_preclose` / `lgdb_clean_ext_tables` / `lgdb_adj_factor_backfill` / `lgdb_backfill_lof_etf` / `lgdb_finalize_pct` / `lgdb_trim_ext_columns` |
| 找不到返回 `Path("data")`（**不抛异常**） | 2 | `etf_adj_factor_from_events` / `etf_adj_factor_derive` |

**语义不一致的实质后果**：前两类在 data 目录不存在时**进程直接退出**（`SystemExit`），
第三类会**静默返回相对路径 `data`**，在 cron 的 cwd 下可能指向一个空目录 → 静默读空 / 写错位置。
这不是风格问题，是**行为分歧**。

**权威在哪**：`backend/app/config.py` 的 `settings.data_dir`。建议收敛方向：`core_rules/` 加
`resolve_data_dir(strict: bool)`，`strict=True` 抛异常（运维脚本用），`strict=False` 返回默认（库代码用）。
**先定权威再转发，不要一次改 13 处。**

复现：`grep -rn "def resolve_data_dir" --include=*.py backend/ scripts/`

### 2.2 `bare_to_symbol` —— 4 份实现

| 文件 | 函数名 | 行 |
|---|---|---:|
| `lgdb_minute_backfill.py` | `bare_to_symbol` | 103 |
| `lgdb_adj_factor_backfill.py` | `bare_to_symbol` | 78 |
| `lgdb_daily_ohlcv_backfill.py` | `bare_to_symbol` | 97 |
| `lgdb_daily_ext_backfill.py` | `bare_to_symbol` | 198 |
| `lgdb_backfill_lof_minute.py` | `_bare_to_symbol`（私有变体） | 86 |

`symbol_codec.py` 自称「唯一入口」，但**实际只有 5 个文件用**：
`plugins/axdata/mapping.py`、`services/s10_momentum.py`、`services/ext_data.py`、
`services/axdata_moneyflow.py`、`services/dragon_tiger.py`。

**注意**：`symbol_codec.py` 自己的注释第 13 行就点名了 `lgdb_minute_backfill.bare_to_symbol`「同上 + 9→SH」，
说明作者知道重复但没收敛。收敛前必须先验证 5 份实现的**边界码段行为是否真的一致**（尤其 9 段 / 4 段 / 8 段北交所），
不一致就先定权威再转发，别假设它们等价。

复现：`grep -rn "def bare_to_symbol\|def _bare_to_symbol" --include=*.py backend/`

---

## 表 3 · 功能—接口—表映射（边界重叠度）

| 指标 | 实测值 |
|---|---:|
| `backend/app/api/*.py` 文件数 | **44** |
| 路由总数（`@router.get/post/put/delete/patch`） | **412** |
| `Data.tsx` 单页直接调用的 `api.*` 方法 | **13** |
| `upgrade-manifest.yaml` `core_patches` | **77**，全部 `L3` |
| 其中 `backend/app/services/` | 35 |
| 其中 `backend/app/api/` | 8 |
| 其中 `frontend/src/`（components+lib+pages+router） | 20 |

**路由最集中的 5 个文件**：`settings.py` 85 / `ext_data.py` 26 / `strategy.py` 24 / `paper.py` 22 / `watchlist.py` 21。

**"散"的结构性来源（有据可依）**：77 处 L3 源码补丁里 **35 处在 `services/`**，
即"改官方服务层行为"是主要扩展手段。`settings.py` 单文件 85 条路由 = 配置面在 api 层没有分域。

**关于方案说的「23 个外挂能力里 14 个是 L3 源码补丁」**：
实测 `plugins/` 只有 4 个（`axdata` / `fuyao` / `stocksdk` / `tdxquant`），
而 `core_patches` 是 77 条**文件级**条目。两个数字口径不同，**方案的「23/14」我无法从当前仓库复现**，
以本表实测数为准。

复现：
```bash
ls backend/app/api/*.py | wc -l
grep -rhoE '@router\.(get|post|put|delete|patch)\(' backend/app/api/*.py | wc -l
./backend/.venv/bin/python -c "import yaml;d=yaml.safe_load(open('docs/upgrade-manifest.yaml'));print(len(d['core_patches']))"
```

---

## 建议的下一步（按风险从低到高）

1. **删 5 个零引用文件（802 行）** — 风险最低。删后跑 `upgrade_surface.py` + 全量 collect 确认无 ImportError。
2. **5 个「有测试但已死」的文件** — 逐个看测试在测什么。若测试只测文件自身（自测自），说明功能整体已死，
   连测试一起删；若测试被别处当工具用，保留。**这一步必须人工判断，不能批量。**
3. **收敛 `resolve_data_dir`** — 先加 `core_rules` 权威实现 + 断言，再逐个转发（同阶段 1/2 打法）。
4. **`bare_to_symbol` 收敛** — 先做 5 份实现的边界码段差异测试，证明等价后再转发。
5. **合并不做** — 表 3 是认知，不是改动清单。合并必然改官方页面/路由，属大规模 L3，与「不动上游」冲突。

**可与数据线并行**：第 1、3、4 步对象不重叠。第 2 步要人工看测试。
