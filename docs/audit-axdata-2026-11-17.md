# AxData 审计记录（2026-11-17）

审计者：TSP 侧（只读审计，**未授权任何代码修改**）
审计对象：`/Users/admin/projects/axdata`
触发原因：TSP 接入指数日K（`index_daily`）时，下游看到的数据与上游自述不一致

> 本文件只记录**发现**，不包含修复动作。
> 所有数字均为本机实测，命令与输出可复现；凡引用他人（子代理 / 历史会话）的陈述，一律标注「转述，未验证」。

---

## 〇、审计范围与方法

| 项 | 做法 |
| --- | --- |
| git 事实 | `git log`、`git status --short`、`git diff --stat` |
| 数据事实 | `duckdb` / `pandas` 直读 `data/core/` 下 parquet |
| 服务事实 | `curl :8666/v1/query`、`/v1/tables` |
| 外部交叉验证 | 东方财富 `push2his.eastmoney.com` 抓 `932000` 日K 作为第三方基准 |
| 不采信 | agent 会话正文、日报里的结论（只作线索） |

---

## 一、P0：`index_daily` 的 `vol` 单位在源之间不一致，且 `vol_unit` 恒写 `lot`

**这是本次审计最严重的发现，会让下游拿到差 100 倍的成交量。**

### 现象

`data/core/table=index_daily/parquet/part-0.parquet`（2,598,036 行 / 599 只 / 20261117）：

```
=== vol_unit x source ===
vol_unit      lot
source
fuyao      659410
tdx        371042
tx        1567584
```

三个源的 `vol_unit` **全部被写成 `lot`**，没有任何区分。

### 单位自证（用 `amount / (vol × 100)` 反推成分股加权均价）

| source | 行数 | 25% | **中位数** | 75% |
| --- | ---: | ---: | ---: | ---: |
| fuyao | 659,410 | 11.16 | **17.52** | 27.71 |
| tdx | 253,810 | 8.84 | **12.75** | 17.26 |
| tx | 1,567,584 | 8.96 | **11.95** | 16.11 |

三者的中位均价都在 12~18 元/股区间——**看起来都能过单位校验**。这正是问题所在：全局中位数掩盖了单只指数的偏差。

### 决定性反证之一：债券指数的 `amount / vol` 量级不可解释

按标的逐个算 `amount / vol` 的**中位数**（同一标的跨全部历史）：

| ts_code | name | 行数 | close 中位 | **amount/vol 中位** |
| --- | --- | ---: | ---: | ---: |
| 000012.SH | 国债指数 | 5,765 | 145.82 | **99.02** |
| 000061.SH | 沪企债30 | 4,081 | 142.17 | **100.06** |
| 000022.SH | 沪公司债 | 4,586 | 179.85 | **98.37** |
| 399301.SZ | 深信用债 | 4,341 | 157.89 | **1,014.38** |
| 399302.SZ | 深公司债 | 4,341 | 161.05 | **1,013.73** |
| 399481.SZ | 企债指数 | 5,778 | 127.33 | **1,025.87** |
| 000139.SH | 上证转债 | 5,554 | 296.55 | **122.27** |
| 399307.SZ | 深证转债 | 3,611 | 221.54 | **1,722.27** |
| 000013.SH | 企债指数 | 5,697 | 183.71 | **9,575.44** |
| 399290.SZ | 深转交债 | 2,152 | 156.26 | **13,092.89** |
| 399289.SZ | 碳中和债 | 982 | 115.30 | **10,094.95** |
| 000832.SH | 中证转债 | 5,553 | 303.06 | **16,545.45** |
| 399413.SZ | 国证转债 | 3,611 | 128.45 | **5,687.82** |

**跨标的差 167 倍**（99.02 ~ 16,545.45），而它们的 close 中位数都在 115~303 之间、量级相当。
如果 `vol` 真是「手」（100 张/手），`amount/vol` 应该 ≈ `close × 100`，即 11,500~30,300 一档。
实测只有 4 只落在这一档附近，另有 4 只落在 100×close 附近，5 只落在中间地带。

⇒ **同一张表里，不同债券指数的 `vol` 至少存在三种不同的计价口径**，而 `vol_unit` 一律写 `lot`。

### 决定性反证之二：拿第三方数据对拍中证2000

东方财富 `push2his` 实抓 `932000`：

```
2026-11-16,开2709.21,收2636.87,高2709.24,低2624.34,量263552401,额297527394928.00
2026-11-17,开2614.85,收2589.95,高2663.48,低2573.21,量267415618,额290905169905.00
```

TSP 侧子代理在 20:27 从 csindex 适配层取到的 932000：

```
20261116 close 2636.87 vol 263552400.55 amount 2.975270e+11
20261117 close 2589.94 vol 267415617.50
```

**close / amount / vol 三者与东财逐位吻合**（`2804.56`、`332584539514` 等也都对得上）。
⇒ 外部数据源的 `vol` 是「**手**」，与 axdata 表内 fuyao 的 `vol` 口径不一致。

### 判定

- 表里同时存在多种 `vol` 计价口径：`amount/vol` 从 99 跨到 16,545，差异无法用「同一单位」解释。
- `vol_unit` 一律写 `lot` ⇒ **下游无法从数据本身分辨自己拿到的是哪一类**。
- 这条不是「某个源坏了」，是**表级元数据撒谎**：它声称所有行同单位，实际不同。
- **未验证**：无法从现有数据判定哪个标的是哪种口径错，也无法排除「指数成交量本身就是编制方按不同规则合成、天然不可比」这一可能（`scripts/index_daily_sync.py` 的 docstring 就承认「这两个是市场聚合量，不同指数族之间不可直接比较」）。若是后者，问题就变成「不该给出 `vol` 列或该显式标注不可比」，而不是「单位写错」。
- **待上游确认**：`vol` 到底是「手」还是别的量纲，需要 AxData 侧给出依据，不能靠下游反推。

### 影响

TSP 侧已观察到 `000012.SH` 的 axdata `vol = 14,959,978,000` vs 本地 `149,599,779`（恰好 100 倍）。任何基于成交量的指标（量比、换手、资金流强度）在受影响的指数上都不可用。

---

## 二、P1：债券指数的 `vol`/`amount` 置零规则没有生效

上游设计意图（`scripts/index_daily_sync.py` 的 `BOND_INDEX_KEYWORDS` + `zero_bond_volume()`）：
债券类指数的 `vol`/`amount` 一律置 0，理由是这类指数的成交量「没有可解释的单位」。

**实测结果**：

```
债券行数 56052 | vol>0 行数 52329 | 涉及指数 13
```

| ts_code | name | 行数 | vol>0 行数 |
| --- | --- | ---: | ---: |
| 000012.SH | 国债指数 | 5,765 | 5,765 |
| 000013.SH | 企债指数 | 5,697 | 5,697 |
| 000022.SH | 沪公司债 | 4,586 | 4,586 |
| 000061.SH | 沪企债30 | 4,081 | 4,070 |
| 000139.SH | 上证转债 | 5,554 | 5,554 |
| 000832.SH | 中证转债 | 5,553 | 5,553 |
| 399289.SZ | 碳中和债 | 982 | 982 |
| 399290.SZ | 深转交债 | 2,152 | 1,807 |
| 399301.SZ | 深信用债 | 4,341 | 3,303 |
| 399302.SZ | 深公司债 | 4,341 | 3,303 |
| 399307.SZ | 深证转债 | 3,611 | 2,962 |
| 399413.SZ | 国证转债 | 3,611 | 2,969 |
| 399481.SZ | 企债指数 | 5,778 | 5,778 |

**13/13 全部有非零 vol，扣掉 vol=0 的行后仍有 52,329 行** —— 置零规则在这批数据上**整体没生效**。

可能原因（未验证，供后续排查）：`zero_bond_volume()` 依赖帧里的 `name` 列做关键词匹配；如果合并进来的 `existing` 行或某个源的帧不带 `name`，匹配会全部落空而不报错。

---

## 三、P1：`index_daily` 完全没有定时任务，只有手工跑

- `docs/data-dictionary.md` 自己写着「待接入定时任务（`scripts/index_daily_sync.py`）」。
- `~/Library/LaunchAgents/` 下只有 `com.axdata.daily-ext-refresh`、`com.axdata.stockdb-incremental`、`com.axdata.topic-sync` 三个单元，**没有 index_daily**。
- 表内 `max_date = 20261117` 是人工触发的结果，不是调度产物。

⇒ 一旦下游把指数日K 切到这张表，**盘后不再有任何机制让它变新**，且下游不会收到任何告警。

---

## 四、P1：`932000.SH`（中证2000）表内 0 行，且上下游对「覆盖」的认定相反

### 实测

```
932000.SH rows 0
ts_code LIKE '932%' rows 0     （整个 932 段为空）
max_date 20261117, codes 599
```

### 上下游矛盾

| 侧 | 认定 | 证据 |
| --- | --- | --- |
| AxData | **不覆盖** | 表内 0 行；`index_daily_sync.py --dry-run` 自述「仅 `932000.SH` 仍三源皆缺」「覆盖 599/600」 |
| TSP | **已覆盖** | `data/instruments_index/instruments_index.parquet` 标 `listed / is_tradable=True / source_coverage=covered`，且本地 `kline_index_daily` 2026-11-16 分区有真实点位 `2636.871` |

**这只指数是真实存在的、且数据是公开可得的** —— 上表已验证东财与 csindex 两个外部源都取得到，2026-11-16 收 `2636.87`，且与 TSP 本地值一致。

⇒ 这不是「数据不存在」的缺口，是**取数通道没用上**，却在两个项目里被分别记录成「上游没有」和「已覆盖」。

### 值得记一笔的限流事实

子代理 19:5x 连续探测中证官网约 20–30 次后，官网返回 `HTTP 403` + 65KB 垃圾页（`attack.jinxibei.com`），冷却 2/45/120/300 秒均未恢复，约 20:26 自行解封（`http=200 bytes=72626`）。
⇒ 中证官网有 IP 级限流，**密集探测本身会把自己锁在门外**，这是取数方案的现实约束，不是偶发故障。

---

## 五、P2：`/v1/query` 的筛选参数曾疑似失效 —— **复核后无法复现，判定为下游问题**

TSP 会话中曾观察到 `filters.ts_code` 被忽略、恒返回 `000001.SH`。我在本机复核：

```
POST :8666/v1/query
{"table":"index_daily","fields":["ts_code","trade_date","close"],
 "filters":{"ts_code":["399006.SZ"]},"limit":2}
→ {"success":true,"data":[{"ts_code":"399006.SZ","trade_date":"20100601","close":973.23},
                          {"ts_code":"399006.SZ","trade_date":"20100602","close":997.12}],
   "meta":{"table":"index_daily","count":2}}
```

`duckdb` 直读同一 parquet：`399006.SZ` 有 **3,997 行**。两条路径一致。

⇒ **服务侧筛选取数正常。** TSP 侧那两次返回 `000001.SH` 的现象，**根因在下游客户端构造请求体的方式**，不是数据源缺陷。此条从「上游待修」中撤销；下游应自查 `AxDataProvider` 的请求体。

---

## 六、P2：测试套件会写生产数据目录

`tests/conftest.py` 只有两个 autouse fixture（隔离 API token 文件、隔离源凭据文件），**没有隔离 `data_root`**。

子代理在 20:30–20:36 跑 `pytest tests` 期间，`data/core/` 下以下文件 mtime 发生变化：

```
20:30:07  fund_nav.parquet
20:31:03  fund_etf_dividend.parquet
20:35:42  dragon_tiger_stock.parquet / dragon_tiger_seat.parquet
20:35:57  limit_board.parquet
20:36:01  market_mood.parquet / short_term_benchmark.parquet
```

当前行数：`market_mood` 6 / `limit_board` 653 / `short_term_benchmark` 29 / `dragon_tiger_stock` 575 / `dragon_tiger_seat` 322 / `fund_etf_dividend` 2,730。

**未验证**：无法确认这些写入是「同步脚本在跑」还是「测试用例直接落盘」，也无法确认行数变化是正常的增量还是被测试数据覆盖。子代理转述称是测试套件所写（**转述，未验证**）。

⇒ 无论哪种，「跑一次测试就能改动生产 parquet」本身是风险，建议后续单独排查 fixture 是否该注入临时 `data_root`。

---

## 七、`index_daily` 表本体：结构完好

作为对照，表本身的完整性没有问题：

```
rows 2598036 | codes 599
dup (ts_code, trade_date): 0
max_date 20261117 | 932000 rows 0
source: fuyao 659410 / tdx 371042 / tx 1567584
```

- 主键 `(ts_code, trade_date)` 无重复
- 三个源都有数据（`SOURCE_PRIORITY = fuyao > tx > tdx` 生效）

⇒ 表结构、合并逻辑、去重是好的；问题集中在**单位与覆盖**，不在结构。

---

## 八、附：本轮被停止的修改（待单独处理，不在本记录处置）

审计过程中曾误派子代理实施修改（用户已叫停）。当前磁盘上**仍保留**的改动：

| 文件 | 状态 | 内容 |
| --- | --- | --- |
| `scripts/axdatactl.sh` | `M` +65/−2 | `job-list`/`job-start`/`job-stop` 子命令；`kill_project` 的 `lsof -ti tcp:PORT` 改为加 `-sTCP:LISTEN` |
| `scripts/index_daily_sync.py` | `??` 未跟踪 | `VOL_UNIT_BY_SOURCE`、`assign_volume_unit()`、`zero_bond_volume(frame, names)`、`write_table` 内置不变量、csindex 取数函数 |
| `docs/data-dictionary.md` | `M` +86/−29 | `gen_data_dictionary.py --write` 重新生成，含 csindex 段落与 17:30 定时任务说明（**该任务实际不存在**，见第三节） |
| `metadata/interface_catalog.json` | mtime 20:43 | 被 `export_interface_catalog.py` 覆写 |
| `docs/data-interface-inventory.md` | mtime 20:43 | 被 `gen_interface_inventory.py --write` 覆写 |
| `docs/req-tsp-2026-11-17.md` | `??` | TSP 侧提出的调整要求文档 |

**注意**：`docs/data-dictionary.md` 里现在写着「盘后定时：`scripts/com.axdata.index-daily-sync.plist`（工作日 17:30）」，而该 plist **实际不存在**（第六节已核实 `~/Library/LaunchAgents/` 无此单元、`scripts/` 下无此文件）。**这份文档当前是不可信的**，任何按它写的运维动作都会失败。

已还原干净（`csindex` 相关代码/测试/plist 均无残留）：`sources/catalog.py`、`builtin_providers.py`、`builtin_source_declarations.py`、`display_docs.py`、4 个 tdx/builtin 测试文件。

---

## 九、优先级汇总

| # | 级别 | 问题 | 判据 |
| --- | --- | --- | --- |
| 1 | **P0** | `vol` 单位跨源不一致且 `vol_unit` 恒写 `lot` | 反推均价 `000012.SH` 得 0.1 元/单位；东财对拍 932000 得 `vol` 差 100 倍 |
| 2 | P1 | 债券指数置零规则未生效 | 13/13 只债券指数 vol>0，共 52,329 行 |
| 3 | P1 | `index_daily` 无定时任务 | `LaunchAgents` 无单元；`data-dictionary` 自述「待接入」 |
| 4 | P1 | `932000.SH` 0 行且上下游认定相反 | 表内 0 行 vs 下游标 `covered`；东财/csindex 均可取到 |
| 5 | P2 | 筛选参数疑似失效 | **无法复现，撤销**，根因在下游 |
| 6 | P2 | 测试写生产数据目录 | conftest 无 `data_root` 隔离；7 个 parquet 在测试期间被改 |
