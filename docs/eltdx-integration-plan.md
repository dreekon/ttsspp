# eltdx 接入方案（2026-11-02）

> 状态：**P0 已落地**（2026-11-02）。P1–P3 未开始。
> 落地区域与实测结论见 [`docs/data-structure.md`](data-structure.md) §四·二；
> 实施中发现的与本文不一致之处已就地标注 ⚠️。
> 本机所有数字来自 2026-11-02 真实探针，不是文档转述。

---

## 0. 一句话结论

eltdx（通达信直连）能接，但它**不是**又一条「日K/分钟K/实时行情」的冗余源——那些 fuyao/LGDB/gtimg 已经覆盖且更稳。
它真正独有的只有四块：**涨停原因与炸板明细**、**市场涨跌家数/最热概念**、**财务三表原始科目**、**资金流主力净额**。
其余能接的（日K/五档/分钟/快照）**接但默认不启用**，只作为离线交叉校验与应急备份。

而「写入 LGDB mydb 做历史存档」——**技术上可行，但我不建议按你想的那样做**，理由见 §7。

---

## 1. 实测事实（决定方案的硬边界）

### 1.1 运行环境

| 项 | 实测值 |
| :--- | :--- |
| 版本 | eltdx 3.3.2，装在 `scripts/trading/.venv`（Python 3.11）；`backend/.venv` 未装 |
| 原生库 | `_native.abi3.so` 是 **Mach-O x86_64**，只能在本机 macOS x86_64 跑 |
| 许可证 | **Non-Commercial Research License**（包内 LICENSE + METADATA classifier 核实），禁止商业使用 |
| 依赖 | eltdx-http 需 fastapi + uvicorn — trading venv 里**没有**；backend/.venv 有（fastapi 0.136.1 / uvicorn 0.47.0） |
| 连接 | 直连通达信 7709 主站，**无需 API Key**，connect 0.0s |

这两条（原生库 + 许可证）直接判死了「做成 `backend/app/plugins/eltdx/` 内置插件」的路线：内置插件进 backend 运行时，许可证随之扩散；且 `docs/external-data-source-packages.md` 明确拒绝含原生库的包。

### 1.2 吞吐与调用上限

| 能力 | 实测 | 坑 |
| :--- | :--- | :--- |
| 股票快照 | 全市场 5657 只 **5.8s**，0 失败 | **单批硬上限 80 只**：请求 100/200/400/600 都只返 80 条且**不报错**；1000+ 抛 `ConnectionClosedError` |
| 五档 | 400 只 1.4s | 单批上限 100（101 抛 `ValueError: codes contains too many items`）；不存在的代码被**静默丢弃**（请求 100 得 87） |
| 日K | 500 只 count=2 用 23.6s | 返回 `dict{full_code: KlineSeries}`；默认不复权 |
| 分钟 | 200 只 11.2s 得 48000 根 | — |
| 财务单表 | 0.2s/只 | 见下 |
| 涨停明细 | 区间 2026-10-01~10-30 一次 **1742 行 0.52s** | 历史可回溯到 **2016-06-01** |
| 交易日历 | `workdays.range` 一次 5057 天 | 日历**不含未来日期** |

### 1.3 独有能力（别处拿不到的）

**A. 涨停/跌停/炸板明细** `f10.limit_up_down_list(start, end, include_summary=False)`
行字段（36 个实测属性）：`trading_date_value`（20261030）、`code`、`full_code`、`name`、`market`、
`limit_type`（**实测 0=跌停 / 1=涨停 / 3=炸板**）、`limit_reason`（如「石油化工」）、`limit_reason_extra`（如「三季报扭亏」）、
`industry`、`seal_amount`、`limit_time`、`broken_count`、`board_level`、`highest_board_level`、`consecutive_limit_days`、`success_rate`。
单日 2026-10-30 共 161 行（0:82 / 1:47 / 3:32）。含拼音列 `ztyy`/`ztyy2` 是原因原文。

> ⚠️ 我早前说过「这是板块雷达第 6 维『主线』的基础」——**这个推断是错的，已被证伪**。
> 情绪雷达 `mainline` 维度（`market_overview_builder.py:563`）吃的是概念/行业榜的 `avg_pct` 与 `count`，
> 即板块成员当日涨跌幅，**不读涨停原因**。所以涨停原因是**纯新增维度**，不能当修复项。

**B. 市场涨跌家数 + 最热概念**：`include_summary=True` 的 `summary` 单元素 tuple：
`N002` 上涨 / `N003` 下跌 / **`N005` 收盘涨停 / `N006` 收盘跌停**；`N004` 语义未证实，
不落库。`N007`,`N008` 成交额 / `N009`+`N010` 最热概念及家数 / `N011`+`N012` 次热 /
`N013`+`N014` 第三。
2026-10-30 实测：涨 893 / 跌 4602 / 收盘涨停 49 / 收盘跌停 86，最热「机器人概念」7 家；
炸板 32 由明细 `limit_type==3` 派生，不是 summary 字段。

**C. 财务三表原始科目**：`f10.finance_report(code, report_type)`
- 只有 `'zcfzb'`（资产负债 71 列 103 期）、`'lyb'`（**利润表必须传 lyb 不是 lrb**，35 列 104 期）、`'xjllb'`（现金流 69 列 100 期）有数据；
  `'lrb'`/`'zycwzb'`/`'grow'` 只返回 3 列壳行（rtype/nhytype/zqname）。
- 列名是科目号 T007/T008…；中文标签需 `field_labels_for(entry, request_body, metadata={'nhytype':0})`，**不传 metadata 得 0 个标签**。
- 银行等行业口径不同（`nhytype` 区分）。

**D. 股本** `f10.capital_structure(code)` → `result_sets[0]`，`T002`=日期、`T003/T004`=总股本、`T010/T011`=流通、`N010`=流通市值口径。600519 实测最新 2026-06-30 总股本 1250081601。

**E. 资金流主力净额** `money_flow.daily(code, include_raw=False)` → `MoneyFlowBlock.records[0]`：
`main_net`、`main_ratio`、`main_buy_super_large_net`/`main_buy_large_net`/`main_buy_medium_net`/`main_buy_small_net`、`total_amount`。
> 注意：`money_flow` **不在 eltdx-http 的 `_API_ROOTS` 里**，走原生网关 `/rpc` 拿不到；但走我们自己写的端点可以。

### 1.4 接不了 / 不接的

- **复权因子**：`corporate.adjustment_factors` 存在，但 TSP 侧 `adj_factor` 数据集语义（前复权因子序列）需专门对齐，P3 再做。
- **日K**：默认不复权 + 500 只 23.6s，比 fuyao dump 慢两个数量级，只做校验。
- **财务五表映射**：eltdx 给的是 T0xx 科目号，TSP 的 `data/financials/` 五表（metrics/income/balance_sheet/cash_flow/shares）是**派生指标口径**，中间要一层映射表，属于独立工作量。

---

## 1.5 三条落库路径的确切机制（2026-11-02 读码核实）

「怎么对接进 TSP」不是一句「起个网关」就完了——数据要真的进 TSP 的库，而 TSP 有**三条**互不相同的落库通道。
选错通道，数据要么进不去，要么进去后被静默覆盖。

| 通道 | 写入目标 | 幂等键 | 谁能写 | 适合 eltdx 的什么 |
| :--- | :--- | :--- | :--- | :--- |
| **A 自定义数据源**（`data/data_sources/*.yaml`） | `data/kline_daily/`、`kline_etf_daily/`、`kline_minute/`、`adj_factor/`、`financials/`、`depth5/` | 各自表规范 | 只在**切 preferences 路由**后生效 | ❌ 不用（见下） |
| **B ext_data 拉取**（`data/ext_data/<id>/config.json`） | `data/ext_data/<id>/timeseries/date=*/part.parquet` | `symbol`（或 `market_level` 表的首列） | 现有 `PullScheduler`，每天定时 | ✅ **独有维度的主通道** |
| **C ext_data JSON 写入**（`POST /api/ext-data/{id}/ingest`） | 同上 | 同上 | 需要 `write:ext` Token | ⚠️ 备选，不作主路径 |

### 通道 A 为什么不用

`backend/app/data_providers/custom/config.py:106` 的 `config_from_dict` 只保留
`{daily, adj_factor, realtime, minute, depth5, full_minute, financial}` 七个数据集名，
**其它键一律静默丢弃**（注意是丢弃，不是报错）。而 eltdx 的涨停原因、市场情绪、资金流都不在这七类里。
就算强行映射到 `realtime`，语义也是错的（一个标的一天会有「涨停」和「炸板」两行，而 realtime 按 symbol 收敛成一行）。

所以通道 A 只承载「能接尽接」的六类股价数据，且**默认不切 preferences**——写了 YAML 也等于没接上，
要接上必须 `PUT /api/settings/preferences/data-providers`，而那是**整轮路由切换**（指数/ETF 一起走），不是「多一个源」。

### 通道 B 的确切行为（这是主通道，细节必须按此实现）

`backend/app/services/ext_data.py:782 write_ext_parquet()` 在 `mode=timeseries` 时：

```
分区 = data/ext_data/<id>/timeseries/date=<snapshot_date>/part.parquet
去重键 = "symbol" if df 里有 symbol 列 else df.columns[0]      ← 关键
```

也就是说：**表里没有 `symbol` 列时，去重键退化成「第一列」**。
`market_level=true` 的市场情绪表就属于这种——第一列是 `date`，一天一行，正确。
但如果第一列是 `limit_reason` 之类的字符串，同一分区内会**按原因去重，把同原因的涨停股全压成一行**。

→ **实施时必须显式指定列顺序，或给每张表加 `symbol` 列**。这是本次读码发现的最隐蔽的坑。

`rows_to_parquet()` → `apply_config_mapping()` 里，`symbol_map`/`code_map` 三选一：
`{"type":"mapped","col":"..."}` 直接取列；`{"type":"computed","from":"symbol"}` 用 `normalize_symbol()` 查维表转 `600519.SH`。
归一时查 `data/instruments/instruments.parquet`，**查不到就按「6 开头 .SH，其余 .SZ」硬猜**，且不含 ETF —— 北交所代码若不在维表里会归错。

`PullScheduler`（`ext_pull.py`）是**进程内后台任务**，随 TSP 主进程 lifespan 启停。它按 `schedule_time`（北京时间墙钟）
或 `schedule_minutes`（间隔）触发，走到 `fetch_and_ingest()` → `fetch_rows_for_date()` → `rows_to_parquet()`。
所以 `pull.url` 必须指向一个**在 TSP 跑着的时候也活着**的服务 —— 这正是 eltdx 网关要常驻（launchd）的原因。

### 分区污染的护栏（已有，但只在特定条件下生效）

`fetch_rows_for_date()` 末尾：`_assert_rows_date_if_dated(pull, rows, target_date)` —— **仅当 `pull.date_param` 已配置**时才校验
「返回行的日期 == 目标分区日期」。若我们配「区间端点但不起 `date_param`」，回补历史时当天数据会写进历史分区，而且**没有任何报错**。

→ **硬约束：`pull.date_param` 必须配，网关必须支持单日查询。** 这也意味着 `MAX_BACKFILL_DAYS=120`
（同步端点，控制请求时长），回补 2016 年起必须**分段跑**（`POST /api/ext-data/{id}/backfill?start=&end=`）。

### 通道 C 的存在意义

`POST /api/ext-data/{id}/ingest`（`api/ext_data.py:1069`）接受 `{date, rows[]}`，走同一个 `rows_to_parquet`，
所以**同一套字段/去重规则**。但它在 `api_gateway.py:107` 只对 `endswith("/ingest")` 放行 `write:ext`。
它的价值是：网关临时挂了时手动补数，以及**回补历史比分段调 backfill 更省事**（一次 POST 上万行）。
但它是同步请求，1400 天 × 161 行 = 22 万行分 400 次 POST，不如网关按日拉。

---

## 2. 接入形态：独立网关进程（单向数据流）

```
eltdx (原生 .so, trading venv)
      │  import
      ▼
scripts/ops/eltdx_gateway.py  ──►  FastAPI 127.0.0.1:8775   （trading venv 起，launchd 常驻）
      │  自己写的扁平端点（不是原生 /rpc 反射）
      ▼
HTTP
      │
      ├─►  (a) 股价类 7 类数据集 → data/data_sources/eltdx.yaml → 现有 GenericHTTPProvider
      └─►  (b) 独有维度        → data/ext_data/<id>/config.json → 现有 ext_data 引擎
                                        │
                                        ▼
                              data/ext_data/<id>/part.parquet 或 timeseries/date=*/
                                        │
                                        ▼
                               backend 只读 Parquet（backend 永不 import eltdx）
```

**为什么不用 eltdx 自带的 `eltdx-http`**：它是 `/rpc` 反射式网关，方法名点分路径、参数要 `(**params)` 关键字绑定，
且 `to_jsonable` 对 dataclass **只序列化 `fields()` 不导 `@property`**（`full_code`/`change_pct` 都拿不到），
也不做 TSP 要的代码格式归一（`600519.SH` ↔ `sh600519`）。自己写 ~200 行扁平端点，一次把格式、单位、批量补齐，比在上游反射层打补丁稳。

**为什么 backend 不 import eltdx**（与已落地的交易日历同一理由，见 `scripts/ops/collect_trading_calendar.py` docstring）：
Non-Commercial 许可证 + import 即连通达信 + 原生 x86_64 .so —— 这三条都不该进 backend 运行时。
eltdx 只在一个「外面」的进程里活着，backend 看到的始终是 HTTP 和 Parquet。

---

## 3. 落地清单

> **P0 实际落地与本文的差异**（2026-11-02 实施时修正，理由见各条）：
>
> - ⚠️ **端口 8765 → 8775**。8765 已被 Hermes（`hermes_feishu_card.runner`，PID 614）占用，
>   且它会返回**自己的** `/health` —— 照本文填 8765 会 curl 到别人身上并误判为「通了」。
> - ⚠️ **没有创建 `collect_limit_board.py`（第 4 项）**。走通道 B（ext_data 的 `PullScheduler` +
>   `backfill`）已经自带按日分区、幂等、失败重试、前端卡片、因子注册，再写一个单向采集脚本
>   等于把同一件事做两遍。§1.5 定通道 B 为主通道时这条就该退场，是本文自相矛盾。
> - ⚠️ **`ext_limit_board` 的 config.json 是 14 个字段不是原计划的 15 个**：没有单独存 `code` 列
>   （`apply_config_mapping` 会自动从 `symbol` 派生），`symbol` 直接由网关归一成 `600519.SH`，
>   不依赖 `symbol_map` 的维表查找（维表不含 ETF/新股）。
> - ⚠️ **`ext_market_mood` 有数据边界 2019-10-28**，本文 §1 没写。网关已内置守卫，
>   超范围返 404 而非 502。
> - ⚠️ **踩到并修掉一个 TSP 共享代码的 bug**：`ext_data.rows_to_parquet()` 用
>   `pl.DataFrame(rows)` 默认只扫前 100 行推断 schema，稀疏列（首 100 行恰好全 null）
>   会被推断成 `Null` 类型，遇到真实值时整批抛 `ComputeError`。回补 2516 个交易日
>   有 11 天因此丢批。修复：`infer_schema_length=None`。回归测试
>   `backend/tests/test_ext_sparse_column_schema.py`。
> - ⚠️ **原始 summary 必须留档（M11，2026-11-06）**：上游同一日期两次调用
>   `N010/N012/N014` 会返回 34/16/34 与 17/8/17，只落派生列就无法复盘。
>   网关现在把 `N002~N014` 原值追加到 `data/eltdx_raw/<kind>/<date>.jsonl`
>   （带 `fetched_at+08:00`、行数、派生行；同日多次调用不覆盖）。
>   目录可用 `TSP_ELTDX_RAW_DIR` 覆盖，写失败只告警不影响取数。

### P0 — 网关与「涨停原因/市场情绪」扩展表（核心价值）✅ 已完成

| # | 文件 | 动作 | 状态 |
| :--- | :--- | :--- | :--- |
| 1 | `scripts/ops/eltdx_gateway.py` | 新建。FastAPI，端点见 §4。**这是唯一 import eltdx 的常驻进程** | ✅ |
| 2 | `scripts/ops/eltdx_gateway.sh` | 新建。launchd wrapper（照 `trading_calendar_daily.sh` 范式：`set -u`、cd TSP_HOME、`PY=scripts/trading/.venv/bin/python`） | ✅ |
| 3 | `~/Library/LaunchAgents/com.tickflow.tsp.eltdx.plist` | 新建。`KeepAlive=true`、`RunAtLoad=true`、日志落 `data/eltdx-gateway.log` | ✅ |
| 4 | ~~`scripts/ops/collect_limit_board.py`~~ | ~~新建。单向采集脚本~~ **已取消**，改走 ext_data 通道 B（见上方差异说明） | ❌ 不做 |
| 5 | `data/ext_data/ext_limit_board/config.json` | `mode=timeseries`、`date_param="date"`、`date_format="compact"`、`schedule_time="18:40"`、`schedule_trading_only=true`；`url=http://127.0.0.1:8775/limit-board` | ✅ |
| 6 | `data/ext_data/ext_market_mood/config.json` | `mode=timeseries`、`market_level=true`（**行=全市场一条，无 symbol 列**），吃 `summary` | ✅ |
| 7 | `backend/tests/test_eltdx_gateway_contract.py` | 新建。**不打网络**：断言网关输出字段/单位、`limit_type` 映射、日期边界、NaN 清洗。实测 **22 例通过** | ✅ |

**P0 的两个必守实现约束**（来自 §1.5 读码，实测均已验证生效）：

1. **`date_param` 必须配** —— 否则 `_assert_rows_date_if_dated` 不生效，历史分区被当日值污染且无报错。
   网关按 `?date=YYYYMMDD` 单日响应，`date_format="compact"` 让 TSP 传 `20261030`。
   实测验证：回补 2026-10-23~10-31 后逐分区检查，每个分区的 `date` 列只有一个值。
2. **`ext_limit_board` 必须带 `symbol` 列**，否则去重键退化成第一列 —— 若第一列是 `limit_reason`，
   同原因的涨停股会被压成一行。实测：单日 165 行 / 165 个唯一 `symbol`，未塌缩。
   `ext_market_mood` 才用 `market_level=true`，其第一列必须是 `date`。

**P0 回补结果**（2026-11-02 完成）：`ext_limit_board` **2527 个分区 / 224,713 行**，
覆盖 2016-06-01~2026-11-02，零跨分区污染。`ext_market_mood` 覆盖 2019-10-28 起。

### P1 — 股价类 7 类数据集（能接尽接，默认不启用）

| # | 文件 | 动作 |
| :--- | :--- | :--- |
| 8 | `data/data_sources/eltdx.yaml` | 新建。`daily`/`realtime`/`depth5`/`minute` 四类真实映射；`adj_factor`/`financial`/`full_minute` **留空不写**（宁可缺也不要错的映射） |
| 9 | `docs/custom-data-source.md` | 追加一节 eltdx 示例与已知单位口径 |

映射要点（都有实测依据）：
- `realtime`：8 列必填；`volume` 用 `total_hand`（已是**手**，**不要**再 /100）；`amount` 已是元；`pct_unit=decimal` 且 `change_pct` 需自己算（`to_jsonable` 拿不到 property）。
- `depth5`：每档 `[价, 手]`，五档，`batch<=100`、`rpm<=30`（与 `depth_service.Cap.DEPTH5_BATCH` 默认一致）。
- `daily`：8 列必填，`volume` 用 `volume_lots`（手），日期 `parse_date(value,'%Y%m%d')`。
- **切换后整轮路由**：一旦把 `realtime_data_provider` 指到 eltdx，指数/ETF 也一起切走——这是能力声明粒度决定的，不是 bug。

### P2 — 独有 f10 维度

| # | 文件 | 动作 |
| :--- | :--- | :--- |
| 10 | 网关加 `/finance`、`/capital`、`/money-flow` 三端点 | 财务三表用**长表**输出（symbol/report_type/period/cell/label/value），避免 71 列 T0xx 硬编码；标签用 `field_labels_for(..., metadata={'nhytype':0})` |
| 11 | `data/ext_data/ext_f10_finance/`、`ext_money_flow/` | 用户确认后再建（见 §6 待决） |

### P3 — 离线校验（按需跑，不进定时）

| # | 文件 | 动作 |
| :--- | :--- | :--- |
| 12 | `scripts/ops/verify_eltdx_vs_fuyao.py` | 新建。抽样 200 只比日K 收盘价、比 LGDB 成交量单位（应恰 100 倍） |
| 13 | `scripts/ops/verify_eltdx_limit_board.py` | 新建。拿 eltdx `limit_type` 计数 vs TSP `price_limits.py` 从日K 推算的涨停数，**差异逐条列出** |

### 文档（收尾必做）

| # | 文件 | 动作 |
| :--- | :--- | :--- |
| 14 | `docs/data-structure.md` | 「数据源分工」与「硬边界」两节回写 eltdx 判定（skill 明确要求） |
| 15 | `docs/agent-facts.yaml` | 加 eltdx 网关端口/job 探针 |
| 16 | `.workbuddy/memory/MEMORY.md` | 记「eltdx 只走单向网关，backend 不 import」「单批 80/100 静默截断」两条坑 |

---

## 4. 网关端点契约（草案）

全部 `GET`，返回数组或对象，代码格式统一 `600519.SH`：

| 端点 | 参数 | 返回 |
| :--- | :--- | :--- |
| `/health` | — | `{ok, version, connected}` |
| `/rpc-lite` | — | 支持的方法清单（自检用） |
| `/limit-board` | `date=YYYYMMDD`（必填，单日） | 行数组：`symbol/date/limit_type/limit_reason/limit_reason_extra/industry/seal_amount/limit_time/broken_count/board_level/highest_board_level/consecutive_limit_days/success_rate` + 首行带 `market_up/market_down/...` 汇总 |
| `/market-mood` | `date=YYYYMMDD` | 单行：`date/up/down/limit_up/limit_down/broken/amount_sh/amount_sz/hot1/hot1_count/hot2/hot2_count/hot3/hot3_count` |
| `/financial` | `symbol=&table=balance|income|cash` | 长表行 `symbol,table,period,cell,label,value` |
| `/capital` | `symbol=` | 行 `symbol,date,total_share,float_share` |
| `/money-flow` | `symbol=` | 行 `symbol,date,total_amount,main_net,main_ratio,super_large/large/medium/small 净额` |
| `/bars`、`/quotes`、`/depth`、`/minutes` | `symbols=&start=&end=` | 7 类数据集用（P1） |

**单位红线**（照 `docs/plugin-development.md`）：volume **手**、amount **元**、`change_pct`/`turnover_rate` **小数制**、
日K **不复权**、分钟 `datetime` 北京墙钟 naive。

---

## 5. 关于 loopx

这一整轮（P0→P3 + 文档）按一个 loopx 项目推进，而不是我逐条自由改：
- 一次性 register 上述 16 项为任务，P0 是关键路径；
- 每步落 commit + 跑测试，收口时统一汇报「做了什么 / 验了什么 / 剩什么」；
- 失败与回滚方式写进 `docs/secondary-development-changelog.md`。

**动工前需要你确认的两件事**：当前工作区有 11 个已改 + 7 个未跟踪文件（含 `lgdb_backfill_lof_etf.py`、
`docs/data-structure.md`、`repair_etf_daily_pollution.py` 等），我**不会**碰它们，但 eltdx 的改动会和它们在同一个工作树里混着 —— 
要么你先提交/暂存，要么我按「新建文件为主、少改存量」的方式做（本方案基本只新增文件，只在 §3 的 9/14/15/16 四处动存量）。

---

## 6. 待你拍板的问题

1. **第一批落库做哪几项？** 我的建议：**只做 P0 两表**（涨停明细 + 市场情绪），跑通「网关→定时拉取→Parquet→前端可见」整条链，
   确认无误后再决定 P2 的三项。理由：P0 的数据量最小（161 行/日）、价值最高、失败成本最低。
2. **回补深度**：涨停明细从 2016-06-01 起全量（约 20 万行，分段跑约 15 分钟），还是只要近 2 年？
3. **财务三表要不要接**？接了还要再做一层 T0xx → 五表派生指标映射（独立工作量，我建议单独立项）。
4. **资金流**：eltdx `money_flow.daily` 的主净额能不能替代现在 `api/moneyflow.py` 走的 LGDB 桥 3021？
5. **LGDB mydb**：改成「ext_data 落 Parquet + 可选只读镜像过去」，你同不同意？

---

## 7. 关于「写入 LGDB mydb 做历史存档」

### 结论：技术上能，但**我不建议**用它来存档 eltdx 数据。

**技术上能做**——写入路径是现成的，不需要碰 LevelDB：
`scripts/trading/scripts/lgdb_client.py` 的 `set/mset/delete` → `_run_remote` SSH 到 NAS →
NAS 上 `python3` 加载 pybao SDK → `stockdb.init(host=LGDB_SDK_HOST)` 直连执行。
2026-10-15 实测 `mset/set/delete` 均可用（文件注释记录）。表结构在 `scripts/trading/scripts/lgdb_schema.py`
（`table:key[:key2]` 两层 key，字段类型 string/float）。走 `mset` 批量写，20 万行量级是分钟级。

**但三个理由让我反对**：

1. **它是写死的存储，没有列**。mydb 是 key-value，字段只能靠 `lgdb_schema.py` 里的 Python 常量约定。
   eltdx 的涨停明细有 16 个字段、财务三表每个 70 列 —— 塞进 KV 后想按 `limit_reason` 聚合、按 `industry` 分组，
   全都得先把整表读进内存再筛。Parquet 是列存，这些正是它的强项。
2. **NAS 侧今天状态存疑**。`curl http://10.10.10.10:7899/?cmd=len&t=日k` 今天超时（exit 28），
   桥 3021 倒是 200 —— 也就是说 **LGDB 不是可靠的一等存储**。把 eltdx 的真实数据往一个偶尔连读都不通的库里存，
   存档的价值就被存储本身的可用性拖没了。
3. **mydb 目前的定位是「共享只读镜像」**，不是分析库。`docs/data-structure.md` 记的四条坑
   （假成功、单键返空、当日键必然不存在、间歇性空 body）全是给它写代码时的防御项。
   「历史存档」要的是**能重放、能校验、能对比**的数据，不是一个需要重试 3 次才读得出来的 KV。

**我建议的替代方案**：eltdx 的独有维度落 `data/ext_data/<id>/timeseries/date=YYYY-MM-DD/`（现有引擎，天生按日分区、幂等、可回补）。
这就是官方数据格式，与 `kline_daily/` 完全同构，**不需要再做年度合并归档**。
这样数据既在 TSP 的库里、也能长期重放，且不引入第二个需要重试的存储。

**如果你要的其实是「别的机器也能读」**：那 LGDB 只镜像两个视图（`limit_board` 按 `date+code`、`market_mood` 按 `date`），
走 `mset` 单向推送，LGDB 充当**只读副本**而不是主库——这样即使 NAS 又超时，TSP 侧照常读 Parquet 不受影响。

---

## 7.5 「现在 TSP 没有的数据」逐项落库表

这是你问的核心。**每一项都写清：进哪个库、哪张表、谁写、什么时候写。**

| eltdx 能力 | TSP 现在有吗 | 落库位置 | 写入者 | 备注 |
| :--- | :--- | :--- | :--- | :--- |
| 涨停/炸板/跌停明细（含原因/封单/连板） | ❌ **完全没有** | `data/ext_data/ext_limit_board/timeseries/date=*/part.parquet` | PullScheduler 18:40 | **P0**，161 行/日（10-30 实测） |
| 市场涨跌家数 / 最热概念 Top3 | ⚠️ 部分（情绪雷达自算，不含概念榜原文） | `data/ext_data/ext_market_mood/timeseries/` | PullScheduler 18:42 | **P0**，1 行/日，`market_level=true` |
| 财务三表原始科目（T0xx，103 期） | ❌ 本地全空（`data/financials/` 五个目录 0 文件） | `data/ext_data/ext_f10_finance/timeseries/` 长表 | PullScheduler 周日 | **P2**，需先做科目→派生指标映射 |
| 股本历史（总股本/流通，18 期） | ⚠️ 有 `shares` 表但空 | `data/ext_data/ext_capital/` | 同上 | P2 |
| 资金流主力净额（超大/大/中/小单） | ⚠️ 走 LGDB 桥 3021，不稳定 | `data/ext_data/ext_money_flow/timeseries/` | PullScheduler 19:10 | **P2**，可作桥的备份源 |
| 股东户数 / 北向持股 / 摘要 | ❌ 无 | 暂不落库 | — | P3 备选 |
| 日K / 分钟K / 五档 / 快照 | ✅ 已有且更稳 | **不落库**，仅离线校验 | — | 见 §1.4 |

**为什么这些都是 ext_data 而不是新建一张 `kline_xxx` 表**：新建表要改 `repo`、`api`、`ext_pages` 三处，
而 ext_data 已经把「按日分区 + 幂等 + 回补 + 前端可视化（`Data.tsx` 扩展数据卡片）+ 因子注册」全做完了。
ext_data 就是 TSP 官方的「非行情类数据落库」通道，**不做第二套**。

> **分区形态**：`date=YYYY-MM-DD/part.parquet` 就是官方数据格式，与 `kline_daily/` 等完全一致，**不合并、不归档成年度文件**。
> （旧的「不要建碎分区」偏好已于 2026-11-02 废弃，见 `docs/data-structure.md` §四。故原清单第 17 项 `archive_eltdx_ext.py` 取消。）

---

## 8. 验证标准（怎么算做完）

- `curl http://127.0.0.1:8775/health` → `{"ok": true}`
- `curl "http://127.0.0.1:8775/limit-board?date=20261030"` → 161 行，`limit_type` 分布 82/47/32
- `data/ext_data/ext_limit_board/timeseries/date=2026-10-30/` 存在且行数 161
- `pytest backend/tests/test_eltdx_gateway_contract.py -q` 全绿（无网络）
- `POST /api/settings/data-sources/reload` 后 eltdx 出现在源列表且 `available=true`
- 停掉网关后：TSP 主流程不受影响（`/api/overview/market` 仍 200），只有 eltdx 表停止更新
- 全量回补后：`limit_type` 计数与 `price_limits.py` 从日K 推算的涨停数差异清单产出，且能解释每一条差异
