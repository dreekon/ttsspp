# AxData 数据源插件（`axdata`）

本地常驻 **AxData** 数据平台（默认 `http://127.0.0.1:8666`）的 TSP 数据源适配层。
纯 HTTP，**新增 Python 依赖 0**（只用后端已有的 `httpx` / `polars` / `pyyaml`）。

## 1. 两条通道（物理上不可合并）

| 通道 | 端点 | 语义 |
| --- | --- | --- |
| 历史 | `POST /v1/query` | **只读已入库数据**，永不请求第三方源 |
| 实时 | `POST /v1/request/tencent_realtime_snapshot` | 临时请求源端快照，**不落库** |

历史表的入库时点由 AxData 侧的采集调度决定，TSP 只读不写：**provider 绝不写
`data/` 下任何文件**，也不写 AxData 目录，进程内缓存只在内存。

## 2. 覆盖范围（实测 2026-11-06）

| 数据集 | 覆盖 | 说明 |
| --- | --- | --- |
| `daily` | 股票 + ETF/LOF/REIT，7,596 行/交易日 | **不含指数**；`asset_type="index"` 空手而归，上层自动回退原源 |
| `realtime` | 股票 + ETF/LOF + 指数（含北证50 `899050.BJ`） | 唯一能补齐 ETF/LOF 的实时源，盘中不再依赖页面私有 gtimg 旁路 |
| `minute` | 1 分钟 K，**覆盖起点 2025-01-02** | 更早恒空（上游硬限制，不填补） |
| `full_minute` | 当日全市场分钟 | 依赖 AxData 当日 ingest；未 ingest 时**如实返回空** |
| `adj_factor` | A 股除权除息事件（dump 全市场 **57,677 条 / 1.5s**） | 走 `stock_adj_factor_fuyao` 事件明细 + **本地 `kline_daily` 前收盘**自算单事件比值；与现有 fuyao 因子 **41,161/41,181 逐位一致（99.95%）**。事件源不含 ETF/LOF → 空手而归并回退原源 |
| `depth5` | 五档盘口（`stock_order_book_tdx`，200 码/批） | 量单位**手**直接透传，与既有 tdxquant 口径一致 |
| `financial` | `metrics` / `income` / `balance_sheet` / `cash_flow` / `shares` | 字段映射到与 fuyao 相同的 canonical 列 |

## 3. 口径依据（全部实测，不是文档推断）

### 3.1 `amount` 单位 = **元**

`510050.SH` 20261106：`vol=6,231,907`（手）× 100 × `close=2.902` ≈ **18.05 亿**，
而 `amount=1,805,510,000`。三只样本（沪深 ETF / LOF / 北交所）全部吻合。

> `/v1/tables/daily` 返回的 `"unit": "thousand CNY"` 是**错误的元数据**，
> 代码里绝不 ×1000。`mapping.check_amount_scale` 每次同步都会校验
> `median(amount / (close × volume × 100)) ∈ [0.5, 2]`，越界打 ERROR。

### 3.2 `vol` = 手，`vol_unit` 非 `lot` 一律拒绝

全库实测（2026-11-08）：`daily` **20,016,039 行**、`minute` 最新分区 **1,752,564 行**，
`vol_unit` **100% 是 `lot`**。因此 `vol` 不需要任何换算，也不允许换算：

| `vol_unit` | 行为 |
| --- | --- |
| `"lot"`（严格相等） | 原值 → float |
| `None` / 空白 | 返回 `None`（未声明单位，不猜） |
| `"share"` 或任何其它值（含 `"LOT"` / `"LOT "` / `"手"`） | 抛 `AxDataUnitError` |

> 不静默 ÷100 的理由：100 倍误差既不抛异常也不会触发任何告警，表格照样渲染得
> 很像对的。一旦上游口径变了，必须让人先看见、确认、再放行。
> `AxDataUnitError` 继承 `ProviderRequestError`，因此日K/分钟历史同步任务会落
> `failed` 并带出原因（`kline_sync._try_custom_minute` 对 `ProviderRequestError`
> 是显式 `raise`，对其它异常才是记日志返空）。
>
> 已知边界：`full_minute` 修复轮（`kline_sync.fetch_intraday_custom_batch`）对
> **任何** provider 异常都是「记 WARNING + 按空轮处理」，因此该路径下单位漂移
> 表现为日志告警而非任务 `failed` —— 这是框架既有策略，本次未改。

### 3.3 `pct_chg` 是百分数、`change` 是元

两个字段名极易搞反：`000001.SZ` 20261106 `change=0.1699`（元）、`pct_chg=1.46`（百分数）。
代码按列名逐个取用，不做任何推断。

### 3.4 `pre_close` 语义陷阱（最关键的校准）

AxData 的 `pre_close` 等于 TSP 的 **`ref_close`（除权参考价，= `pct_chg` 的分母）**，
**不是** TSP `kline_daily_ext.pre_close` 的「原始昨收」。

除权日样本 `688610.SH` 20261019：

```
AxData : close=79.21  pre_close=80.57  ref_close=80.5717  pct_chg=-1.69
TSP    : 原始昨收 = 113.00（前一交易日 20261016 的 close）
```

→ **`pre_close` 绝不透传**。canonical `kline_daily` 本就没有这两列，`get_daily`
严格只出 8 列（`symbol/date/open/high/low/close/volume/amount`），顺手透传会把
26 列灌进分区（`_persist_daily_chunks` 在「目标分区不存在」时不走 `normalize_frame`）。
将来若要接管 `kline_daily_ext`，正确映射是 `AxData.pct_chg → ext.pct_chg`（同为百分数）、
`AxData.ref_close → ext.ref_close`，**不是** `pre_close`。

### 3.5 代码归一：北交所优先，指数沿用源端后缀

`ts_code` 后缀与 TSP `symbol` 同构，但仍必须过 `mapping.to_symbol`（内部复用
`services/symbol_codec.py` 的 `bare_code` + `symbol_from_bare`），因为：

- `eastmoney_stock_realtime_snapshot` 会把 `920xxx` 标成 `.SH` → 规则优先于源端后缀
  （`920085.SH → 920085.BJ`，这是 2026-10-29 `kline_etf_daily` 事故的根因）；
- 反之**指数**裸码不可判定交易所（`000001.SH` 上证指数 vs `000001.SZ` 平安银行；
  `899050.BJ` 北证50 在纯规则下会落到 `.SZ`）→ 这类码沿用源端后缀。

### 3.6 实时 `change_pct` 百分数 → 小数制

源端 `change_pct=1.46` → 契约 `0.0146`；`amplitude_pct` 同口径。
`volume` 源端已是手（`000001.SZ` 实时 1,640,276 = 当日 `vol`），不再 ÷100。
`turnover_rate` **刻意留空**：源端为百分数、入口契约为小数制，宁缺勿错，由 enriched
用股本口径回算（与 fuyao 现状一致）。

### 3.7 `adj_factor`：事件明细自算，**不用** AxData 现成的两个因子接口

两个现成接口实测都不可用：

| 接口 | 实测缺陷 |
| --- | --- |
| `stock_adj_factor_lgdb` | `event_multiplier` 只有 **3 位小数**；且**漏配股** —— 99 条配股事件里 **98 条**返回 `mult=1.0`，会让 92 只股票复权价错 |
| `stock_adj_factor_tdx` | 日频前复权因子反推单事件倍数，与 TSP 差 **1e-4 ~ 1e-2**，远超 `_merge_adj_factor_store` 的 `1e-9` 变化阈值 → 每次同步都误判「因子变了」并触发全市场 enriched 重算 |

所以走**第三条路**（与 fuyao 插件同一口径）：

```
stock_adj_factor_fuyao（同花顺 adjustment-factors dump，每股口径、含配股）
  + 本地 kline_daily 原始收盘（前收盘）
  + 交易所公式 ref = floor(((P - D + AR·AP) / (1 + S + AR)) * 100 + 0.5) / 100
  → ex_factor = P / ref   （单事件比值，非累积）
```

全量对拍（2026-11-09，41,223 条 fuyao 计算行）：**41,161 条逐位一致（99.95%）**，
41,181 条可对上（余 42 条本地缺该标的 K 线）。

**为什么前收盘必须用本地 `kline_daily` 而不是 AxData `daily`**（这条最容易踩）：

1. `daily` 有**停牌期空洞** —— `000825.SZ` 2018-04-16 ~ 2018-09-14 整段缺失，
   除权日 2018-07-10 只能回看到 2017-06-30 的收盘，因子算成 1.0584 而正确值是 1.0417；
2. `daily` 的 `ts_code` 有**代码复用错配** —— `302132.SZ` 2014 年收盘是重组前旧标的
   的 5.6 元档，TSP 本地是 17.22 元。

只用 `daily` 时逐位一致率仅 **98.7%**（40,626/41,153），换成 `kline_daily` 后 99.95%。
读取方式是一次 `scan_parquet` 投影 3 列 + 标的下推，全市场 1,570 万行 2.6s。

剩余 20 条差异是 **fuyao 自身配价缺陷**（`600704.SH` 2020 年、`002249.SZ` 2026-10-30
等：fuyao 存的前收盘不是前一交易日收盘），不是本次引入的 —— 复核时按 `prev_close`
是否等于本地前一根收盘即可判定。

事件源**只含股票**（无 ETF/LOF/REIT），ETF 空手而归并由 `kline_sync` 回退原源。
`stock_capital_changes_tdx` 保留为回退通道（主源抛错时启用），但它**漏配股**，
回退时必打 WARNING。

## 4. 节流与降级

| 场景 | 行为 |
| --- | --- |
| `get_realtime()` | 全市场 ≤500 码/批（≈17 批/轮）；整轮 TTL=10s；两轮最小间隔 15s |
| `get_realtime_symbols()` | 单 symbol 缓存 TTL=5s，只拉缺口，不放大成全市场 |
| 实时整轮失败 | **软失败**：返回上一轮缓存帧（无缓存则 `[]`）+ WARNING，绝不抛给轮询线程 |
| 日K/分钟明确失败 | 抛 `ProviderRequestError` → 同步任务 `failed` 且原因含 AxData（AC-8） |
| 空窗口（停牌/休市/未 ingest） | 返回空 DataFrame（合法语义，`meta.count == 0` ≠ 失败） |
| 未知表 / 未知字段 | HTTP 404 + `{"detail": ...}` → 抛错（不是 `{success:false}` 信封，必须分流） |
| 截断（`count == limit`） | 自动切半日期窗口续取；单日仍截断 → 抛错（`/v1/query` 无 offset） |

## 5. 已知限制（如实记录，不粉饰）

1. **`daily` 不含指数**：AxData `core.daily` 只有个股/基金。路由到 axdata 时指数日K
   由上层回退 fuyao（`_sync_custom_daily` 收到 0 行 → `-1` → 原路径）。
2. **`minute` 起点 2025-01-02**：更早的分钟回测拿不到，`MINUTE_COVERAGE_START` 常量
   与 README 同源，不填补。
3. **当日新鲜度依赖 AxData 自己的采集调度**：AxData 的盘后增量目前是手动跑的，
   `full_minute`「当日非空」只有在 AxData 当日 ingest 后成立；未 ingest 时如实为空。
4. **`full_minute` 的 242 根/日**：实测 `000001.SZ` 20261106 为 242 根（含 09:30 与
   13:00 边界），与既有 `kline_minute` 分区行数逐位一致 —— 说明本源与 lgdb 同源。
5. **实时 universe 取自 TSP 维表**（`instruments` + `instruments_etf`，8,160 只）：
   维表缺失时退化为「AxData daily 最近 14 天出现过的代码」并打 WARNING。
6. **进程内缓存**：单进程部署假设；多实例部署时各自持有一份缓存（与
   `docs/plugin-development.md` 记录的已知限制一致）。
7. **不复权**：`get_daily` 返回不复权原始价，复权一律由 `adj_factor` + enriched 管道处理。
8. **`adj_factor` 事件源不含基金**：`stock_adj_factor_fuyao` 的 dump 只有股票，
   ETF/LOF 空手而归 → `kline_sync` 回退原源（与 fuyao 对 ETF 的行为一致）。
9. **`adj_factor` 依赖本地 K 线**：前收盘取自 `data/kline_daily`；本地完全没有该标的
   K 线时无法配价，如实跳过该事件（不伪造因子）。全量实测有 2,090 个事件属此类，
   绝大多数是本地库起点（2000-01-04）之前或早已退市无本地数据的标的。

## 6. 回退

任一能力可在设置页切回原源，立即生效、无需重启（`preferences.data_source_stamp()`
在同一轮内被检查）。彻底停用：在 `plugin.yaml` 加 `hidden: true` 后重启，或直接删除
`backend/app/plugins/axdata/` 目录 —— `fuyao` 与 lgdb 的 30 个引用点一行未改。

## 7. 测试

```bash
cd backend && uv run --with pytest --with pytest-asyncio \
  python -m pytest tests/test_axdata_*.py -q
```

全部离线：`tests/fixtures/axdata/*.json` 是 2026-11-06 的真包快照，
假 client 注入覆盖分页/截断/空页/软失败/缓存命中/节流窗口；只有 AC-1/AC-6 的端到端
验收需要 AxData 在跑。
