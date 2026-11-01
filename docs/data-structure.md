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
| ETF/LOF 实时价 | **gtimg**（qt.gtimg.cn） | **2085 / 2152 只** | 2026-10-26 起已覆盖全市场（之前只有 S10 池 11 只）。实现：`services/gtimg_realtime.py` ← 待切到桥 `/realtime`，见 §三 适配层 |
| 基金净值 | **本地** `data/fund_nav/part.parquet` | 15 只（S8 池） | LGDB 回退；上游 eastmoney |
| 股票日K / 复权 / 财务 | fuyao dump | 全市场 | |
| 分钟K / 全量分钟 | gtimg 盘中 + LGDB 盘后 | 沪深 5216 只 | 北交所 352 只只有 buffer 合成，无官方 OHLC |
| **ETF 日K（历史）** | **LGDB 回补**（`services/lgdb_backfill_lof_etf.py`） | 2005-02-23 起，5264 分区，1699 只 | volume = 手（LGDB 股 ÷100 round）；**不是 TickFlow** |
| **ETF 日K（当日盘中）** | 无 | — | 回补只写历史，盘中当日不更新 |

### 两条硬边界（实测确认，不必再试）

1. **`fuyao snapshot_all()` 只返回股票**。5578 条全部落在 300/002/600/688/920 代码段；`51x/58x/15x/16x`（ETF/LOF）**0 条**。`provider.iter_daily()` 亦硬编码 `if asset_type != "stock": return` → **fuyao 给不了 ETF 日K**。
2. **TickFlow 当前 Free 档**。任何实时行情调用直接抛 `PermissionError: 免费服务不支持实时行情数据`。只有 `adj_factor` / `financial` / `kline.daily.*` 可用。

**推论**：ETF/LOF 的盘中价只能走 gtimg。这不是设计选择，是唯一可行路径。

### ETF 日K 的来源澄清（2026-10-23 纠错）

旧文档写「ETF 日K = TickFlow Free 档」**是错的**。实测证据：

| 判据 | 实测值 | 结论 |
| :--- | :--- | :--- |
| 时间跨度 | 2005-02-23 → 2026-10-22，**5264 个分区**，逐年 240+ | TickFlow Free 不可能有 2005 年数据 |
| volume 口径 | 按「手」解释 vwap 落在 close ±5%：**1699/1699 = 100%**；按「股」：0/1699 | 符合 LGDB 回补的 `round(股/100)` |
| 标的数增长 | 2005 年 1 只 → 2014 年 61 → 2020 年 228 → 2026 年 1699 | 随 ETF 上市增长，典型历史回补特征 |

**真实来源**：`services/lgdb_backfill_lof_etf.py` 一次性回补（`--what etf`）。这是**脚本写入**，不走日常 `daily_data_provider` 路由 —— 所以看 `daily_data_provider=fuyao` 无法推出 ETF 日K 的来源，必须查数据本身。

**当日盘中 ETF 日K（2026-10-23 已补）**：由 `services/intraday_persist.py` 在分钟落盘后聚合
（`_aggregate_minute_to_daily` → `append_etf_daily` + `_build_etf_enriched_daily` → `append_etf_enriched`），
`source="gtimg_agg"`。读取端点扫的是 **`kline_etf_enriched`**（`_scan_etf_daily_symbol`），故 raw 与 enriched 必须同时写。

- 口径（2026-10-22 与官方日K 对照 1699 只）：`close` **100% 完全一致**；
  `open` 99.3% / `high` 98.6% / `low` 99.9% / `volume` 99.9% 在 0.5% 误差内。
  差异来源：官方日K 含 09:25 集合竞价极值，分钟根从 09:30 起。
- 覆盖策略：次日 **19:00**（2026-10-26 由 15:35 后移，见 changelog §22）`daily_pipeline`
  的 `sync_and_persist_etf_daily` 重拉一年窗口，
  以 `keep="last"` 覆盖为官方口径（`_optimistic_upsert_partition`）。故 `gtimg_agg` 是
  「盘中可用、收盘近似、次日转正」。
- `source` 列取值：`gtimg_agg`（当日分钟聚合）/ `lgdb_backfill`（历史回补）。
  历史 5265 分区已回填，全表统一 9 列。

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

## 三、LGDB 接口（10.10.10.10:7899）

2026-11-01 起读服务在 **NAS（`10.10.10.10`，Linux 版 stockdb）**。原 `10.10.10.15:7899`
降到备份机并已停服：`stockdb-service` 计划任务已删，`.15` 只负责下载与快照。
所以 **`.15:7899` 返 502/拒连属预期，不是故障，也不要试图启它**。

代码统一走 `backend/app/services/lgdb_endpoint.py`（可用环境变量 `LGDB_URL` 覆盖）。
`docs/agent-facts.yaml` 的 `lgdb.endpoint` 是这一事实的真源。

### 查询语法

```
GET http://10.10.10.10:7899/?cmd=keys&t=<表名>&json=1        # 列出某表所有键
GET http://10.10.10.10:7899/?cmd=vals&t=<表名>&json=1        # 整表值（小表用）
GET http://10.10.10.10:7899/?cmd=get&t=<表名>:<key>[:<key2>]&json=1
GET http://10.10.10.10:7899/?cmd=len&t=<表名>&json=1
```

**全表 `len` 实测约 10 秒**（1 亿级键），客户端超时须给到 60s 以上，
代码侧用 `httpx.Timeout(15.0, read=120.0)`。单只标的查询是毫秒级。

**只支持 `get / vals / keys / len / reload`**。直接 POST 或带 `method` 参数返回 400 `only get/vals/keys/len/reload commands supported`。

### 四个必记的坑

1. **假成功**：`bridge.mjs` 失败时仍 `exit 0` 并返回 `{"ok":false}`，启动日志会打印「桥接完成」。判可用**必须**看 `/api/settings/data-sources` 的 `available` 字段。
2. **单键返空**：个别 `get` 会返空，须改用 `vals`（或重试）。**日期键格式是 `YYYYMMDD` 不是 `YYYY-MM-DD`**，带横线必然返 `[]`（这是最常被误判成「数据没有」的一条）。
3. **当日键必然不存在**：LGDB 是历史库，`日K:<code>:<今天>` 永远返 `[]`。**不要硬拼当日键**——会返 `[]` 被重试逻辑判为失败，白烧 3 次退避（实测单只 ~0.5s，S10 曾因此慢 6 秒）。正确做法：先 `keys` 再取字典序末键。
4. **间歇性空 body**：同一请求连发数次，结果在正常 JSON 与 0 字节之间随机跳，且每次失败的标的不同。必须带重试。（2026-10-23 复测：连发 20 次 0 次复现，属低频问题，**不要拿它当探针失败的第一解释**，先怀疑表名/key 拼错。）

### 适配层（`10.10.10.10:3021`）—— TSP 实际调的是这一层

TSP 的 `data/data_sources/lgdb.yaml` **不直连 `.15:7899`**，而是走 `.10:3021` 的 `lgdb-tsp-bridge`。这一层是 **POST + JSON**，字段名固定：

```bash
curl -s -X POST http://10.10.10.10:3021/minute -H 'Content-Type: application/json' \
  -d '{"symbols":["600519.SH"],"start_time":"2026-10-21 09:30:00","end_time":"2026-10-21 15:00:00"}'
```

端点：`/daily` `/minute` `/adj_factor` `/moneyflow` `/realtime`。

#### 桥在哪、谁写的、怎么改（2026-10-26 补，起因见下）

**桥的代码不在本仓库**，跑在 NAS 上：

```
10.10.10.10:/vol1/1000/appdata/lgdb-tsp-bridge/bridge.py    # v1.3.4 / 2026-10-14
进程: /usr/bin/python3 bridge.py --port 3021   (root, 开机自启)
```

> 这一段是补的坑：2026-10-26 要给「ETF 实时」补数据源时，因为 grep 不到桥，
> 误以为 gtimg 只能直连，又写了一份 `services/gtimg_realtime.py` —— 而桥的
> `/realtime` **主源本来就是 gtimg**（v1.3.0 起），功能已存在 12 天。
> 改数据源前先看这张表，不要只看仓库。

| 端点 | 上游 | 备注 |
| :--- | :--- | :--- |
| `GET/POST /realtime` | **腾讯 gtimg**（`qt.gtimg.cn/q=`，500 只/批，0.24s） | v1.3.0 起为主源；vibe-astock 降为回退 |
| `POST /minute` | **LGDB `分钟k` 表**（不是 gtimg！） | 当日洞见下 |
| `POST /daily` | LGDB `日k` 表 | 未复权真实价 |
| `POST /adj_factor` | LGDB `mult` 单事件复权比 | 非累积，由 TSP 自行建链 |
| `POST /moneyflow` | LGDB 资金流表 | — |
| `GET /health` | — | 返回 `version` / `uptime_seconds` |

**`/realtime` 用法**（`symbols` 可省略 = 全市场，走 60s 进程缓存）：

```bash
curl -s "http://10.10.10.10:3021/realtime?symbols=510300.SH,501225.SH"
# → {"data":[{"ts_code","name","last","pre_close","open","high","low",
#              "vol","amt","pct","change_amount","amplitude","turnover",...}]}
```

实测批量上限 **500 只/请求**（500 正常，超过需再验证）；返回字段名是 `ts_code`/`vol`/`amt`/`pct`。

**桥已修过的坑（改桥前必读）**：

| 版本 | 修的什么 |
| :--- | :--- |
| v1.3.2 | gtimg 成交量单位 —— **科创板 688/689 返回「股」**，其余（ETF/主板/创业板/北交所）是「手」，按代码判定 |
| v1.3.1 | 全市场代码清单分层取数（LGDB → TickFlow → vibe）+ 本地 `allcodes_cache.json` |
| v1.3.0 | 实时主源 vibe-astock → **gtimg** |
| v1.0.3 | `get_adj_events()` 改逐 key `get()` 配对，消除 `zip(keys,vals)` 顺序耦合 |
| v1.0.1 | 复权因子二次累乘缺陷 |

#### `minute` 与 `full_minute` 指同一个端点（务必理解）

`lgdb.yaml` 里两个数据集 **url 完全相同**（都是 `POST /minute`），区别只在 TSP 侧传的时间窗口：

| 数据集 | 消费者 | 窗口 |
| :--- | :--- | :--- |
| `minute` | 盘后分钟同步 / API 补拉 | 调用方指定（历史某日） |
| `full_minute` | 官方 `MinuteRefreshService` 盘中修复轮 | **当日 00:00 → 现在** |

**关键事实：LGDB 的当日分钟K 是盘后才入库的。** 盘中查当日窗口恒为空：

```
分钟k:600519:20261022*  → 242 条
分钟k:600519:20261023*  → 242 条
分钟k:600519:20261026*  → 0 条     ← 当日盘中
```

所以「让 LGDB 提供 full_minute」在**盘中不可能成立**，这是上游数据时序决定的，不是桥的缺陷。
`minute_refresh_enabled` 因此保持 **false**（上游默认值）。

**别把「调错了」误判成「桥挂了」**（2026-10-23 实测踩过）：

| 错误姿势 | 返回 | 真实原因 |
| :--- | :--- | :--- |
| `GET /minute?symbol=...` | **404** | 方法不对（要 POST） |
| POST 但传 `start`/`end` | **400** `Missing required fields: symbols, start_time, end_time` | 字段名不对 |
| POST 传 `start_time`/`end_time` | **200** + `{"data":[...]}` | ✅ 正确 |

### 字段口径（2026-10-23 实测）

- **`volume` 单位 = 股**，TSP 契约 = 手，须 ÷100（实测 600519 日K 桥 3351400 vs 本地 33514，恰 100 倍；分钟K 239 根里 98.3% 恰好 100 倍）。
  换算方式**不统一**：`plugins/fuyao`、`plugins/tdxquant` 用 `floor(股/100)`，`services/lgdb_*_backfill.py`（minute/daily_ohlcv/daily_ext/lof_etf）用 `round(股/100)`。整百股等价，非整百股差 1 手 —— 改回补代码时别混用。
- **`amount` 单位 = 元**，与 TSP 一致，不换算。
- **`pre_close` 只在早年错**：2014 年区间恒为前日 `close` 的 0.42~0.44 倍（未复权口径），近 6 日 0 处异常。近年涨跌计算安全；早年复权链推算必须换 `adj_factor`。
- **北交所分钟K 是硬缺口**（2026-10-23 复测）：gtimg `mkline` 对 `bj920000` 返 `m1: []`；桥 `POST /minute` 对 `920000.BJ` 返 `{"data": []}`，沪深同参数返 242 根。
  ⚠️ **别被「BJ 行数 > 0」误导** —— 2026-10-23 起当日分区确实有数万行 BJ，但 `source` 全是 `intraday_buffer`（快照合成，无官方 OHLC）；10-19~10-22 分区 BJ 行数为 0。
  判据必须看 `source` 构成（出现 `gtimg`/`lgdb` 才算官方数据），**不要写死行数**——盘中每 300s 落盘一次，同一天内实测从 37061 涨到 40591。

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
├── kline_etf_daily/          ETF 日K原始 (2005 起 5265 分区; 9 列含 source)
├── kline_etf_enriched/       ETF 日K含指标
├── kline_etf_daily_ext/      ETF/LOF 扩展字段 (3099 分区, 2014 起, 2084 只)
├── ~~kline_fund_daily_ext/~~  已废弃 2026-10-23 → 数据并入 kline_etf_daily_ext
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

- S10 池里 `501225`（全球芯片LOF）/ `160723`（嘉实原油LOF）是 **LOF 不是 ETF**。
  **2026-10-23 已并入 `instruments_etf`**（383 只 LOF，`asset_type="etf"`），名称取自 LGDB 日K 行的 `name` 字段（该字段只有直连 `.15:7899` 的 `cmd=get` 才返回，走桥 `3021` 不返回）。
  并入后 `resolve_asset_type` 对 LOF 返回 `"etf"`，故 **LOF 的日K/分钟K 走 ETF 链路**（`kline_etf_daily` / `kline_etf_enriched` / `kline_etf_minute`），读取端点无需改。
- **`kline_fund_daily_ext` 已废弃**（2026-10-23）：LOF 并入 `instruments_etf` 后，主体日K/enriched/分钟K
  全部走 ETF 链路，扩展字段也随之统一到 `kline_etf_daily_ext`（3097 分区 / 586,363 行已迁入，含 383 只 LOF
  + 8 只只在 fund 表里的分级基金/北交所）。相关脚本的 `fund` 分支已删除或改指 etf 表。
  备份：`data/.backup/kline_{fund,etf}_daily_ext-20261023.tgz`。
- 遗留 8 只标的（`560000/560650/560890` 分级基金、`832317/833874/833994/920305/920680` 北交所）
  **不在任何维表、也没有主体日K**，其 ext 数据实际不可达；未加入维表以免页面出现空行标的。
- `kline_etf_minute/` **2026-10-23 已有数据**（8 个分区：10-14~10-23，1759 只 ETF/LOF，约 40 万行/日，source=gtimg）。
  此前为空的原因是 `intraday_buffer` 源码写死「只累积股票」、`quote_service` 只传 `stock_records`，ETF 从未进过分钟链路；
  现由 `intraday_persist.py` 单独建 ETF 标的池（`repo.get_etf_instruments()`），并按上游原生分表写入 `kline_etf_minute`。
- 北交所 352 只（`920xxx.BJ`）分钟K无官方 OHLC：gtimg `mkline` 返 `m1: []`、LGDB 桥返 `{"data": []}`。当日分区里那数万行 BJ 全是 `source=intraday_buffer`（快照合成），**判缺口要看 source 不能只看行数**。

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

- [ ] 新增/移除数据源，或改动某类数据的来源（如 ETF 日K 现由 LGDB 回补脚本写入，若改走日常 provider 路由须同步本节）
- [ ] 改动字段口径（单位、复权方式、涨跌幅表示法）
- [ ] 新增/删除本地数据目录，或改变分区规范
- [ ] 改动净值表结构或读写约定
- [ ] 发现新的数据源硬边界（如「某接口不返回某类标的」）

**自动兜底**：`docs/agent-facts.yaml` 登记带探针的易变值；`memory_audit.py` 每周一 07:30 自动验活并报告漂移。本文的结构性描述无法自动探活，靠上述清单人工保证。
