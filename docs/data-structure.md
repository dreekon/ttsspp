# TSP 数据结构与数据源参考

> **用途**：`AGENTS.md` 只留指引，本文承载「改数据相关代码时才需要」的细节。
> **维护责任**：改动数据源、字段口径、本地布局后**必须同步本文**，否则 agent 会按过期文档写错代码。
> **最后核对**：2026-10-23（对应 TSP v0.3.12）。
> 易变值（数量/版本/端口）真源是 `docs/agent-facts.yaml`，本文不重复登记，只讲结构与口径。

---

## 一、数据源分工

| 数据 | 来源 | 覆盖 | 说明 |
| :--- | :--- | :--- | :--- |
| 股票实时行情 | **fuyao**（aicubes.cn） | 5578 只 | 盘中只推活跃/大盘股（约 1432 只），中小盘 4131 只靠盘后 dump 补齐 |
| ETF/LOF 实时价 | **gtimg**（qt.gtimg.cn） | 1759 只 ETF + LOF | 2026-10-23 接入 S10 |
| 基金净值 | **本地** `data/fund_nav/part.parquet` | 15 只（S8 池） | LGDB 回退；上游 eastmoney |
| 股票日K / 复权 / 财务 | fuyao dump | 全市场 | |
| 分钟K / 全量分钟 | LGDB `10.10.10.15:7899` | 沪深 5216 只 | 北交所 352 只恒空 |
| ETF 日K | TickFlow Free 档 | 1759 只 | 盘中不实时更新 |

### 两条硬边界（实测确认，不必再试）

1. **`fuyao snapshot_all()` 只返回股票**。5578 条全部落在 300/002/600/688/920 代码段；`51x/58x/15x/16x`（ETF/LOF）**0 条**。
2. **TickFlow 当前 Free 档**。任何实时行情调用直接抛 `PermissionError: 免费服务不支持实时行情数据`。只有 `adj_factor` / `financial` / `kline.daily.*` 可用。

**推论**：ETF/LOF 的盘中价只能走 gtimg。这不是设计选择，是唯一可行路径。

---

## 二、gtimg 接口细节

**端点**：`https://qt.gtimg.cn/q=<code1>,<code2>,...`（批量 GET，实测 200 只/请求、20 并发无异常、无限频）

**代码格式**：`sh`/`sz`/`bj` + 6 位数字（如 `sh510300`）。转换规则见 `backend/app/services/gtimg_minute.py::tsp_symbol_to_gtimg`，注意北交所 `920*`→`bj`、`900*`→`sh`（曾把 9 开头一律当沪B 导致 920 段整段缺失）。

**响应**：**GBK 编码**，每行形如 `v_sh510300="1~名称~510300~现价~昨收~今开~成交量~...";`，字段以 `~` 分隔。

| 下标 | 含义 | 备注 |
| :--- | :--- | :--- |
| `[1]` | 名称 | 中文，故必须 GBK 解码 |
| `[3]` | 现价 | 停牌/未开盘时为 0 或等于昨收 |
| `[4]` | 昨收 | **交易所官方口径**，实测与 fuyao 399/399 完全一致 |
| `[6]` | 成交量（手） | 为 0 时「0.0% 涨跌」不代表真实平盘，展示层应置 `—` |
| `[30]` | 时间戳 | `YYYYMMDDHHMMSS`，可据此判行情新鲜度 |
| `[31]` | 涨跌额 | |
| `[32]` | 涨跌幅 **%）** | **百分数**（-1.12 表示 -1.12%） |

**三个必须处理的坑**：

1. **单位不一致**：gtimg `[32]` 是百分数，fuyao 通道用小数制（-0.0112）。混用时必须 `÷100` 对齐，否则涨跌幅会放大 100 倍。
2. **失败不返错误码**：无效代码/空参数都返回 HTTP **200** + `v_pv_none_match="1"`。解析时校验字段数 `>= 33` 即可自然跳过，不会把空值当真实价格。
3. **无 SLA**：无文档、无使用条款、无变更通知，腾讯可随时改格式或关闭。**必须容错**——捕获异常后回退到其他源，绝不阻断页面。

**缓存建议**：盘中 3 秒 TTL。页面轮询 30 秒，多标签页可共享一次请求。

---

## 三、LGDB 接口（10.10.10.15:7899）

### 查询语法

```
GET http://10.10.10.15:7899/?cmd=keys&t=<表名>&json=1        # 列出某表所有键
GET http://10.10.10.15:7899/?cmd=vals&t=<表名>&json=1        # 整表值（小表用）
GET http://10.10.10.15:7899/?cmd=get&t=<表名>:<key>[:<key2>]&json=1
GET http://10.10.10.15:7899/?cmd=len&t=<表名>&json=1
```

**只支持 `get / vals / keys / len / reload`**。直接 POST 或带 `method` 参数返回 400 `only get/vals/keys/len/reload commands supported`。

### 四个必记的坑

1. **假成功**：`bridge.mjs` 失败时仍 `exit 0` 并返回 `{"ok":false}`，启动日志会打印「桥接完成」。判可用**必须**看 `/api/settings/data-sources` 的 `available` 字段。
2. **单键返空**：`.15` 的个别 `get` 会返空，须改用 `vals`（或重试）。
3. **当日键必然不存在**：LGDB 是历史库，`日K:<code>:<今天>` 永远返 `[]`。**不要硬拼当日键**——会返 `[]` 被重试逻辑判为失败，白烧 3 次退避（实测单只 ~0.5s，S10 曾因此慢 6 秒）。正确做法：先 `keys` 再取字典序末键。
4. **间歇性空 body**：同一请求连发数次，结果在正常 JSON 与 0 字节之间随机跳，且每次失败的标的不同。必须带重试。

### 中文表名全集

结构化定义见 `scripts/trading/scripts/lgdb_schema.py`（含字段类型与 key 约定）：

| 表名 | 分组 | 本地是否已覆盖 |
| :--- | :--- | :--- |
| `日k` / `分钟k` / `复权` | K线 | ✅ 本地 parquet |
| `基金净值` | ETF 净值 | ✅ `data/fund_nav/` |
| `每日板块` | 行业板块行情 | ❌ 缺 |
| `每日概念` | 概念板块行情 | ❌ 缺 |
| `每日大盘` | 大盘行情 | ❌ 缺 |
| `每日情绪` | 市场情绪 | ❌ 缺 |
| `每日板块情绪` | 市场情绪 | ❌ 缺 |
| `每日龙虎榜` | 龙虎榜 | ⚠️ 仅缓存 json，非结构化表 |
| `每日两融` | 两融日度 | ❌ 缺 |
| `同花顺竞价异动` | 同花顺采集 | ⚠️ 仅缓存 json |
| `同花顺大单` | 同花顺采集 | ❌ 缺 |
| `同花顺自选` | 同花顺采集 | ❌ 缺 |
| `同花顺行业资金流` | 同花顺采集 | ❌ 缺 |
| `资金流水` | 用户交易记录 | ❌ 缺 |

---

## 四、本地数据布局

```
data/
├── kline_daily/              股票日K原始       date=YYYY-MM-DD/part.parquet
├── kline_daily_enriched/     股票日K含约60指标  ← 页面/策略主要读这个
├── kline_daily_ext/          股票日K扩展字段 (pre_close/pct_chg/pe_ttm/pb/total_mv…)
├── kline_etf_daily/          ETF 日K原始
├── kline_etf_enriched/       ETF 日K含指标
├── kline_etf_daily_ext/      ETF 扩展字段
├── kline_fund_daily_ext/     基金/LOF 扩展字段 (S10 的 LOF 靠这个)
├── kline_index_daily/        指数日K
├── kline_index_enriched/     指数日K含指标
├── kline_minute/             分钟K (symbol/datetime/OHLC/volume/amount/source)
├── fund_nav/part.parquet     基金净值 (code/date/nav/acc_nav/source/created_at)  ← 2026-10-23 新建
├── instruments/instruments.parquet            股票维表
├── instruments_etf/instruments_etf.parquet    ETF 维表 (1759 只)
├── instruments_index/                         指数维表
├── adj_factor/ adj_factor_etf/                复权因子
├── ext_data/ext_gn_ths/  ext_hy_ths/          同花顺概念/行业分类 (snapshot)
├── dragon_tiger/             龙虎榜缓存 json (接口响应原样，非结构化表)
├── auction_benchmark/        竞价异动缓存 json
└── user_data/                secrets.json / api_tokens.json / auth.json / preferences.json
```

**分区规范**：除 `fund_nav`（单文件全历史）外，日级数据统一 `date=YYYY-MM-DD/part.parquet`。**不要建碎分区**（用户明确偏好年/月粒度粗文件）。

**易踩的坑**：

- S10 池里 `501225`（全球芯片LOF）/ `160723`（嘉实原油LOF）是 **LOF 不是 ETF**，不在 `instruments_etf` 维表 → `get_name_map` 解析不到名称，需从 LGDB 日K 行的 `name` 字段兜底。
- `kline_etf_minute/` 至今为空（`etf_symbol_count=0`），链路无数据，非故障。
- 北交所 352 只（`920xxx.BJ`）分钟K恒为空，属数据源硬缺口。

---

## 五、净值表专项

**文件**：`data/fund_nav/part.parquet`（单文件，全历史）

| 列 | 类型 | 说明 |
| :--- | :--- | :--- |
| `code` | str | 6 位代码，如 `513100` |
| `date` | date | 净值日期 |
| `nav` | f64 | 单位净值 |
| `acc_nav` | f64 | 累计净值涨幅（%），可能为 null |
| `source` | str | `eastmoney` |
| `created_at` | str | 采集时间戳 |

**读写约定**：

- 读：`app/api/s10_premium.py::_load_navs()` —— **本地优先**，本地为空才回退 LGDB 并打 warning。进程内缓存 600s（净值日内不变）。
- 写：`scripts/trading/scripts/collect_nav_morning.py::_write_local_nav()` —— 与 LGDB **双写**，按 `code+date` 去重保最新，用 `tmp.replace()` 原子替换避免读侧读到半个文件。
- 上游：eastmoney `https://fund.eastmoney.com/pingzhongdata/<code>.js`，正则 `Data_netWorthTrend`。QDII 净值 T+1 公布，故采集跑在每天 09:10（`tb_nav_morning`）。

**为什么搬本地**：本地读盘 ~2ms vs LGDB 秒级，且 LGDB 有间歇返空问题。LGDB 现在是「第二副本 + 回退」，不再是唯一存储。

---

## 六、行情服务内部机制

**实时行情刷新**（`backend/app/services/quote_service.py`）：

- 后台线程轮询，`interval_s=6`；`get_quotes_compat()` 只覆盖**股票**（`get_enriched_today` 的上游是股票 enriched 表）。
- `etf_symbol_count` 恒为 0 —— 因为 fuyao 快照不含 ETF（见第一节），非配置问题。
- `data_integrity` 的收盘定版阈值必须对齐 `quote_service._FINAL_BOUNDARY["close_final"]=15:00`。曾用 15:30 把已定版数据误判成「盘中快照」→ 触发全市场重拉 → 429 限流 + 挤占实时行情。

**分钟K三条写入链**（这是 `width 9 vs width 8` 报错的根源）：

| 链 | 列数 | 说明 |
| :--- | :--- | :--- |
| 盘后同步 | 8 列 | 无 `source` |
| 分时缓冲落盘 | 9 列 | 含 `source` |
| 回补脚本 | 视版本 | |

polars 的 `concat`/`vstack` **按位置对齐**（`diagonal` 也只按名不按序），缺列分区一旦被 `_write_minute_partition` 读到旧数据再 concat 就抛错。修复见 `kline_sync.py` 的 `_MINUTE_CANONICAL_COLUMNS` / `_align_minute_columns` / `_read_minute_partition_wide`（缺列识别为残缺→整体重建，不做 null 填充）。

---

## 七、更新本文件的时机

以下任一改动后**必须同步本文**：

- [ ] 新增/移除数据源，或改动某类数据的来源（如 ETF 日K 从 TickFlow 切到 fuyao）
- [ ] 改动字段口径（单位、复权方式、涨跌幅表示法）
- [ ] 新增/删除本地数据目录，或改变分区规范
- [ ] 改动净值表结构或读写约定
- [ ] 发现新的数据源硬边界（如「某接口不返回某类标的」）

**自动兜底**：`docs/agent-facts.yaml` 登记带探针的易变值；`memory_audit.py` 每周一 07:30 自动验活并报告漂移。本文的结构性描述无法自动探活，靠上述清单人工保证。
