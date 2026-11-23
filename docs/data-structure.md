# TSP 数据结构与数据源参考

> **用途**：`AGENTS.md` 只留指引，本文承载「改数据相关代码时才需要」的细节。
> **维护责任**：改动数据源、字段口径、本地布局后**必须同步本文**，否则 agent 会按过期文档写错代码。
> **最后核对**：2026-11-10（对应 TSP v0.3.34；本次仅校正 ETF 日K 主源口径 —— 已切 axdata 且 508/180 自 10-08 断供，其余章节仍为 2026-11-07 核对结果）
> 易变值（数量/版本/端口）真源是 `docs/agent-facts.yaml`，本文不重复登记，只讲结构与口径。
> ⚠️ **2026-11-22：LGDB 已停用。** `data/data_sources/lgdb.yaml` 已删除、多数 LGDB 采集/分析脚本已停用（文件仍保留），
> 读服务 `10.10.10.10:7899` 不可达。两融 `collect_margin` 仍依赖 `lgdb_client.py`/`lgdb_writer.py`；
> `collect_nav_morning.py` 与 `daily_board_review_v6.py` 文件仍在库且仍被现有调度引用，另行处理。**本文中凡出现 LGDB 的段落，一律按「历史口径」阅读**——
> 它们仍解释了历史上某些数据是怎么来的、坑在哪里，但**不再是当前可用的取数通道**。
> 现行取数：AxData（`127.0.0.1:8666`，适配层 `backend/app/plugins/axdata/`）+ 本地 ext 表。
> **唯一例外：两融（`daily_margin`）仍依赖 LGDB**，因为 AxData 16 张表里没有两融。

---

## 一、数据源分工

| 数据 | 来源 | 覆盖 | 说明 |
| :--- | :--- | :--- | :--- |
| 股票实时行情 | **fuyao**（aicubes.cn） | 5578 只 | 盘中只推活跃/大盘股（约 1432 只），中小盘 4131 只靠盘后 dump 补齐 |
| ETF/LOF 实时价 | **gtimg**（qt.gtimg.cn），经桥 `10.10.10.10:3021/realtime` | 见下方「ETF 实时覆盖三档口径」 | fuyao 快照不含 ETF（见硬边界 1）、TickFlow Free 档拿不到 → 只能走 gtimg。桥自 v1.3.0 起实时主源即 gtimg。实现 `quote_service._fetch_etf_realtime_via_bridge()`（**不是** `services/gtimg_realtime.py`，该文件 2026-10-26 已删且从未提交过） |
| 基金净值 | **本地** `data/fund_nav/part.parquet` | 15 只（S8 池） | LGDB 回退；上游 eastmoney |
| 股票日K / 复权 / 财务 | fuyao dump | 全市场 | |
| 分钟K / 全量分钟 | gtimg 盘中 + LGDB 盘后 | 沪深 5216 只 | 北交所 352 只只有 buffer 合成，无官方 OHLC |
| **ETF 日K（日常增量）** | **axdata**（`daily` 表，本地 `127.0.0.1:8666`；**内容是 LGDB 日k 的副本**） | 随日更写入 canonical；**LGDB 对 508/180 自 2026-10-08 断供**，见下方专节 | TSP 侧 `daily_data_provider` 只有 axdata 一个；但 axdata 只直连 LGDB `.15:7899` 复制，**不是独立数据源**。不复权原始价，volume=手、amount=元 |
| **ETF 日K（历史底仓）** | **AxData 回补**（`services/axdata_backfill_lof_etf.py`，2026-11-14 起；10 月前那批历史由已删除的 LGDB 脚本写入） | 2005-02-23 起，5264 分区，1699 只 | 脚本写入，**不走 provider 路由**；写的是 2026-10 之前的历史，不是当前增量来源 |
| **ETF 日K（当日盘中）** | **gtimg 分钟聚合** | 当日写 `*_live`，日更后由 `_promote_live_only_rows` 并入 canonical | 见下方「当日盘中」段 |
| **涨停/跌停/炸板明细** | **eltdx**（通达信），经网关 `127.0.0.1:8775/limit-board` | 2016 起全市场 | 表 `data/ext_data/ext_limit_board/`。含涨停原因、封单额、连板高度、炸板次数。**TSP 其它源都没有**（fuyao/TickFlow/LGDB 均无） |
| **市场情绪（涨跌家数 + 最热概念）** | **eltdx**，经网关 `127.0.0.1:8775/market-mood` | **2019-10-28 起** | 表 `data/ext_data/ext_market_mood/`。边界日之前通达信无此汇总，网关返 404 |

### 两条硬边界（实测确认，不必再试）

1. **`fuyao snapshot_all()` 只返回股票**。5578 条全部落在 300/002/600/688/920 代码段；`51x/58x/15x/16x`（ETF/LOF）**0 条**。`provider.iter_daily()` 亦硬编码 `if asset_type != "stock": return` → **fuyao 给不了 ETF 日K**。
2. **TickFlow 当前 Free 档**。任何实时行情调用直接抛 `PermissionError: 免费服务不支持实时行情数据`。只有 `adj_factor` / `financial` / `kline.daily.*` 可用。

**推论**：ETF/LOF 的盘中价只能走 gtimg。这不是设计选择，是唯一可行路径。

### ETF 实时覆盖：三个口径不能混用（2026-11-02 实测）

**同一个「ETF 覆盖率」有三个不同数字，混用会导致误判。** 分母恒为 ETF/LOF 维表行数，差别全在分子怎么取：

| 口径 | 请求 | 语义 | 用途 |
| :--- | :--- | :--- | :--- |
| **A 生产路径** | `GET /realtime`（不带 symbols） | 桥返回全市场默认快照（含股票，~7700 条），与维表求交 | **这才是用户实际看到的数**。`provider.get_realtime()` 无参即走这条 |
| **B 显式分批** | `POST /realtime` + 500 只/批遍历维表 | 按维表逐只点名查询 | 覆盖率上限，但生产代码不走 |
| **C 真缺** | A、B 都取不到 | 认购款/新发等桥侧无行情的标的 | 唯一可归因「非能力缺失」的部分 |

`B − A` 是「桥默认列表未收录但有行情」的标的，**不能用「退市/暂停」解释**：实测缺口里含 158036（卫星ETF华夏）、158037、158040 等活跃新 ETF，它们 10-23~10-30 的 `kline_etf_daily` 连续有数据。

> ⚠️ **A 口径是脆弱成功**：`_fetch_etf_realtime_via_bridge()` 在桥返回 0 条命中时只打 `logger.warning("桥 /realtime 本轮 ETF 命中 0 条…疑似接口异常")` 然后 `return []`，整轮行情继续但不含 ETF。实测出现过连续 3 次 502（gtimg 整批失败后回退到已停用的 vibe 8910）后才 200。**排查「ETF 价格不动」先看这条日志，它不会变成红色错误。**

当前值以 `docs/agent-facts.yaml` 的 `data_source.etf_instruments_count` 探针为准；本文不写死数字（口径本身才是长期有效的信息）。

### ETF 日K 的来源澄清（2026-10-23 纠错）

旧文档写「ETF 日K = TickFlow Free 档」**是错的**。实测证据：

| 判据 | 实测值 | 结论 |
| :--- | :--- | :--- |
| 时间跨度 | 2005-02-23 → 2026-10-22，**5264 个分区**，逐年 240+ | TickFlow Free 不可能有 2005 年数据 |
| volume 口径 | 按「手」解释 vwap 落在 close ±5%：**1699/1699 = 100%**；按「股」：0/1699 | 符合 LGDB 回补的 `round(股/100)` |
| 标的数增长 | 2005 年 1 只 → 2014 年 61 → 2020 年 228 → 2026 年 1699 | 随 ETF 上市增长，典型历史回补特征 |

**真实来源**：历史上那批历史底仓由已删除的 LGDB 回补脚本一次性写入（`--what etf`），
2026-11-14 起同类回补改由 `services/axdata_backfill_lof_etf.py` 从 AxData `daily` 取数。
两者都是**脚本写入**，不走日常 `daily_data_provider` 路由 —— 所以看 `daily_data_provider=fuyao` 无法推出 ETF 日K 的来源，必须查数据本身。

**当日盘中 ETF 日K（2026-10-23 已补，2026-11-07 改 live）**：由 `services/intraday_persist.py`
在分钟落盘后聚合（`_aggregate_minute_to_daily` → `append_live_daily_asset("etf", …)` +
`_build_etf_enriched_daily` → `append_live_enriched_asset("etf", …)`），写入
**`kline_etf_daily_live` / `kline_etf_enriched_live`**，`source="gtimg_agg"`。
读取端点仍扫 canonical `kline_etf_enriched`，canonical 没有当日分区时才回退 live。

### ETF 日K 当前链路：LGDB → axdata → TSP（2026-11-10 实测纠正）

上一节写的「LGDB 回补」是 **2026-10 及更早**的做法。现在是三段链路，**axdata 不是独立数据源，它是 LGDB 的镜像**：

```
LGDB 日k 表（10.10.10.15:7899 供 axdata，10.10.10.10:7899 供 TSP 桥）
   └─ axdata 复制（docs: 只连 .15，只读拉取，落 axdata data/core/）
        └─ TSP daily_data_provider = axdata → canonical kline_etf_daily
gtimg 分钟聚合 → kline_etf_daily_live → _promote_live_only_rows → canonical（兜底）
```

| 项 | 实测（2026-11-10 10:25） |
| :--- | :--- |
| 配置 | `data/user_data/preferences.json` → `daily_data_provider: axdata`，TSP 侧单一源、无回退 |
| axdata 的来源 | `axdata/docs/stockdb-integration.md`：axdata **只直连 `10.10.10.15:7899`** 拉 stockdb(LGDB)，落 `data/core/`。所以 **axdata 的日K = LGDB 日k 的副本**，不是独立口径 |
| 断点位置 | **在 LGDB 本身**：`日k:508001:20261109` 在 `.15` 与 `.10` **两台都返 `[]`**，而 `日k:510300:20261109` 两台都有 → 不是 axdata 拉漏，也不是 TSP 写漏 |
| 断供范围 | `2026-09-30` LGDB 对 508/180 满覆盖（`59 / 27`），`2026-10-08` 起只剩 **6 只**（508000 / 508017 / 180102 / 180203 / 180301 / 180603），`86 − 6 = 80` 只再没有新行；单只全历史也止于 09-30 |
| 为什么中间几天看着是满的 | canonical 在 `10-23 ~ 11-06` 有 59/27，是因为那几天 **gtimg 聚合直接写 canonical**（11-07 改 live 之前的老路径），**掩盖**了 LGDB 的缺口，不是 LGDB 恢复了 |
| 其他基金码段 | 159/160/161/501/502/506/510~518/588 等仍在更新（`2026-11-09` axdata 全表 7588 行） |

**性质是 LGDB 日更断供，不是 axdata 能力缺失，也不是 TSP 丢数**（定位过程纠正过两次：
先误判为「axdata 长期不含」——只看两天就外推；再误判为「axdata 是独立源」——没查复制关系）。

在此背景下 canonical 必须能吃到 live 独有品种，否则每个交易日都少 80 只：
`index_sync._promote_live_only_rows()` 在日K同步后把 `*_live` 里 canonical 没有的品种
按 `source=gtimg_agg` merge 进 canonical（只增不减、幂等、不创建缺失分区）。
详见 `docs/secondary-development-changelog.md` §42。

**历史洞（未修，待拍板）**：canonical 在 `10-08 ~ 10-22` 共 11 个交易日 + `10-27`
缺这 80 只，合计 **960 行次**。其中 `10-14 ~ 10-22` 与 `10-27`（640 行次）的
ETF 分钟K 齐全（86/86），可由分钟聚合回补；`10-08 ~ 10-13`（320 行次）连分钟K
都只有 282 只左右，本地无法重建，只能等 LGDB 侧补数。

> 排查口诀：ETF 日K 少品种，先把「LGDB → axdata → canonical」三段分开验，
> 用 `日k:<code>:<ymd>` 直查 LGDB 两台实例确认断点在哪一段；
> 不要假定 axdata 是独立源，也不要假定有别的兜底。

- 口径（2026-10-22 与官方日K 对照 1699 只）：`close` **100% 完全一致**；
  `open` 99.3% / `high` 98.6% / `low` 99.9% / `volume` 99.9% 在 0.5% 误差内。
  差异来源：官方日K 含 09:25 集合竞价极值，分钟根从 09:30 起。
- 覆盖策略：次日 **19:00**（2026-10-26 由 15:35 后移，见 changelog §22）`daily_pipeline`
  的 `sync_and_persist_etf_daily` 重拉一年窗口，发布 canonical `kline_etf_daily`。
  canonical 一旦有该日分区，`phase=auto` 读取即忽略 `*_live`；故 `gtimg_agg` 是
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

代码侧 2026-11-14 起已无 LGDB 直连：`services/lgdb_endpoint.py` 等最后 3 个模块
随 AxData 迁移删除。本节描述的是**读服务本身**的部署事实（`docs/agent-facts.yaml`
的 `lgdb.endpoint` 是真源）；TSP 运行时不再调用它。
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
- **股票的 `pre_close` 不是 `pct_chg` 的分母**：它是原始昨收，除权日与交易所参考价相差可达 28pp。2026-11-06 起 `kline_daily_ext` / `kline_etf_daily_ext` 新增 `ref_close`（股票 = `close/(1+pct_chg/100)`，ETF = `pre_close`），算涨跌幅/涨跌停/振幅优先用它或直接用 `pct_chg`。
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
| `资金流水` | 用户交易记录 | ✅ `data/user_trades/`（唯一来源；个人账目不进行情数据平台） |

---

## 三·五、裸 6 位代码 → symbol：唯一入口 `app.services.symbol_codec`

成交/持仓（`data/user_trades/part.parquet`）、LGDB 回报、自选导入拿到的都是**裸 6 位代码**（`600519`），
而 `kline_daily` / `kline_etf_daily` / `instruments*` 存的是**带交易所后缀的 symbol**（`600519.SH`）。
这条转换 2026-11-05 前在至少 10 处各写一遍，其中 4 处是真错（都造成过事故或静默丢数）：

| 位置 | 原写法 | 后果 | 现状 |
| :--- | :--- | :--- | :--- |
| `s10_momentum._symbol_of` | `569`→SH 判在北交所之前 | 顺序与统一判据相反（对 920xxx 侥幸未错） | 走 `symbol_from_bare` |
| `dragon_tiger.derive_thscode` | 只认 4/8 段 → 漏 `920` | 920xxx 返 `None`，北交所上榜记录被静默丢弃 | 走 `symbol_from_bare` |
| `ext_data.normalize_symbol` | 只查股票维表 + 回退「6→SH 其余→SZ」 | 2269 只 ETF/LOF 全进股票分支，其中 1174 只（50x/58x 沪市基金）被写成 `.SZ` | 走 `symbol_from_bare` + 两张维表的 lookup |
| `scripts/…/sync_positions_to_lots.py` | `sym[0] in "569"`→SH | **北交所持仓写成 920xxx.SH**（正是「持仓→日K」链路） | 内联同一判据 |

**判据（维表优先，规则兜底）**：裸码先查 `instruments`（股票）与 `instruments_etf`（ETF/LOF）两张维表 ——
实测两张表 `code` 唯一且互不重叠（5890 + 2269 只），命中即确定。维表查不到（新上市、未同步）才回退纯规则：

```python
if c.startswith(("920", "43", "83", "87", "88")): return c + ".BJ"   # 必须最先判
if c[0] in "569":                                 return c + ".SH"
return c + ".SZ"
```

**不要在本模块之外再拼 `.SH/.SZ/.BJ`**；也不要用 `resolve_asset_type` 代替它 —— 那个吃的是**带后缀** symbol，
裸码一律落到 `stock` 分支。取行情接口（gtimg/通达信）的 `sh600519`/`bj920178` 用 `external_vendor_code()`，
它与存储 symbol 是两套格式。守卫：`backend/tests/test_symbol_codec.py`（含「纯规则 vs 生产维表全量零不符」对账）。

## 四、本地数据布局

```
data/
├── kline_daily/              股票日K原始       date=YYYY-MM-DD/part.parquet
├── kline_daily_live/         股票盘中日K（canonical 发布后自动失效）
├── kline_daily_enriched/     股票日K含约60指标  ← 页面/策略主要读这个
├── kline_daily_enriched_live/ 股票盘中指标（窄表，重启后需重算）
├── kline_daily_ext/          股票日K扩展字段 (pre_close/pct_chg/pe_ttm/pb/total_mv…)
├── kline_etf_daily/          ETF 日K原始 (2004 起; 列签名 3 种, 见 §六)
├── kline_etf_daily_live/     ETF 盘中日K（分钟聚合，source=gtimg_agg）
├── kline_etf_enriched/       ETF 日K含指标
├── kline_etf_enriched_live/  ETF 盘中指标
├── kline_etf_daily_ext/      ETF/LOF 扩展字段 (2014 起; 列签名 2 种, 见 §六)
├── ~~kline_fund_daily_ext/~~  已废弃 2026-10-23 → 数据并入 kline_etf_daily_ext
├── kline_index_daily/        指数日K
├── kline_index_daily_live/   指数盘中日K
├── kline_index_enriched/     指数日K含指标
├── kline_index_enriched_live/ 指数盘中指标
├── kline_minute/             分钟K (symbol/datetime/OHLC/volume/amount/source)
├── kline_minute_live/        股票盘中分钟K
├── kline_etf_minute_live/    ETF/LOF 盘中分钟K
├── fund_nav/part.parquet     基金净值 (code/date/nav/acc_nav/source/created_at)  ← 2026-10-23 新建
├── user_trades/part.parquet  用户交易流水 (date/seq/code/action/qty/price/fee/cash_balance) ← 读侧主源
├── instruments/instruments.parquet            股票维表
├── instruments_etf/instruments_etf.parquet    ETF/LOF 维表
├── instruments_index/                         指数维表
├── adj_factor/ adj_factor_etf/                复权因子
├── ext_data/ext_gn_ths/  ext_hy_ths/          同花顺概念/行业分类 (snapshot)
├── dragon_tiger/             龙虎榜缓存 json (接口响应原样，非结构化表)
├── auction_benchmark/        竞价异动缓存 json
└── user_data/                secrets.json / api_tokens.json / auth.json / preferences.json
```

### 4.0 canonical / live 分层（2026-11-07）

同一份行情现在有**质量层**，不是两张不同事实：

- **canonical**（`kline_daily`、`kline_etf_daily`、`kline_minute`、`*_enriched` 等）：
  只由盘后 owner 发布（`daily_pipeline` / `etf_daily_pipeline` / `index_pipeline` /
  `minute_pipeline` / LGDB 回补）。研究、回测、因子、历史接口默认只认这一层。
- **live**（`*_live`）：盘中实时/分钟聚合写入，`point_in_time=intraday_provisional`。
  canonical 一旦发布同一**日期分区**（`date=YYYY-MM-DD/part.parquet`），live 对 auto 读取立即失效，
  **不自动 merge**；live 只补 canonical 完全没有的日期。
- **读取 phase**：`auto` = canonical 优先、live 只补 canonical 缺的日期；
  `canonical` = 只读 canonical；`live` = 只读 live。
  `/api/kline/daily`、`/api/kline/daily/latest` 已支持 `phase`，响应带
  `phase/as_of/is_final/quality_flags/live_used`。
- **单写者**：`_write_daily_partition` 对 canonical 要求显式 `writer`，匿名写入直接拒绝；
  该守卫只覆盖日/日 enriched 分区写入口，分钟/直写 parquet 脚本仍需逐路径审查。
- **生命周期**：live 热保留 5 个交易日，之后归档到 `data/archive/live/`，
  超过 30 天删除；canonical 永久保留。任务每天 03:30 跑
  `app/services/live_retention.py`，CLI 默认 dry-run：
  `python scripts/ops/live_retention.py --data-dir data`。

**分区规范**：除 `fund_nav` 与 `user_trades`（均为单文件全历史）外，日级数据统一 `date=YYYY-MM-DD/part.parquet`。
这是**官方数据格式**，所有日级表（含 `ext_data/<id>/timeseries/`）一律照此，不做年/月合并。
旧有的「不要建碎分区（年/月粒度粗文件）」偏好**已于 2026-11-02 废弃**，不要再据此写合并/归档脚本。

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
  现由 `intraday_persist.py` 单独建 ETF 标的池（`repo.get_etf_instruments()`），按资产分表写入：
  **盘中写 `*_live`**（`kline_minute_live` / `kline_etf_minute_live`，2026-11-07 起），
  canonical `kline_minute` / `kline_etf_minute`（上游原生分表，v0.1.60 引入）只由盘后回补/官方同步发布。
  取数源 2026-11-10 起默认 AxData `minute_live`（`source=axdata`），未覆盖标的回落 gtimg，
  见 [`intraday-minute-source-axdata-2026-11-10.md`](intraday-minute-source-axdata-2026-11-10.md)。
- 北交所 352 只（`920xxx.BJ`）分钟K无官方 OHLC：gtimg `mkline` 返 `m1: []`、LGDB 桥返 `{"data": []}`。当日分区里那数万行 BJ 全是 `source=intraday_buffer`（快照合成），**判缺口要看 source 不能只看行数**。

### 4.1 采集/回补脚本与运行环境（结构性事实）

> 2026-11-01 补入（原在 `MEMORY.md`，按治理规范迁到此处：结构性事实归 L1 之外的文件）。

| 脚本 | 职责 | 运行环境 |
| :--- | :--- | :--- |
| `scripts/trading/scripts/import_trades.py` | 同花顺「查询 → 历史成交」导出流水导入 | backend venv |
| `scripts/trading/scripts/s10_live_signal.py` | S10 动量实盘信号 | backend venv |
| `backend/app/services/axdata_backfill_lof_etf.py`（`python -m app.services.axdata_backfill_lof_etf`） | ETF/LOF 日K 回补（写 `kline_etf_daily`），从 AxData `daily` 取数 | backend venv |
| `scripts/trading/scripts/build_news_count.py` | 新闻热度聚合 | **`scripts/trading/.venv/bin/python3`**（venv 内无该依赖） |
| `scripts/trading/scripts/import_news_to_ext.py` | 新闻写入 ext 表 | trading venv |
| `scripts/trading/scripts/collect_etf_adj_factor.py` | ~~ETF 复权因子采集（LGDB 方案 B）~~ **已弃用**：LGDB 源已下线，功能由 `app.services.etf_adj_factor_derive` 接管（读本地 axdata 数据，不依赖外部源）。脚本保留仅供回滚 | 原 trading venv（缺 pydantic_settings，11-07 起写盘即崩） |

运维类脚本在 `scripts/ops/`：`memory_audit.py`/`memory_sync.py`（只读体检）、`rotate_logs.sh`、`premarket_facts.py`（盘前事实，早报区块0）、`dsh_rpc.py`/`dsh_schedule_migrate.py`、`stockdb_mirror_deploy.md`。

### 4.2 `kline_etf_daily` 曾被股票数据污染（2026-11-02 发现并已修复）

**事故**：2026-10-29 19:47 跑当时的 LGDB 回补脚本（已于 2026-11-14 删除）时，4 个分区被写进全市场股票数据，行数从 ~2100 涨到 7600+：

| 分区 | 修复前行数 | 其中 ETF | 其中股票 | 其中 `920xxx.SH` | 修复后 |
| :--- | :-: | :-: | :-: | :-: | :-: |
| 2026-10-20 | 7611 | 2088 | 5215 | 308 | **2088** |
| 2026-10-21 | 7603 | 2081 | 5214 | 308 | **2081** |
| 2026-10-22 | 7612 | 2089 | 5215 | 308 | **2089** |
| 2026-10-23 | 7696 | 2172 | 5216 | 308 | **2172** |

#### 根因：三个独立缺陷叠加

| # | 缺陷 | 代码位置 | 后果 |
| :-: | :--- | :--- | :--- |
| **A** | 后缀判定顺序错：`f"{c}.{'SH' if c[0] in '569' else ('BJ' if c.startswith(('920',...)) else 'SZ')}"` | `run()` | `920xxx` 首位是 `9`，先命中 `"569"` 分支 → 308 只北交所写成 `.SH`（维表里是 `.BJ`） |
| **B** | 标的来源只信 ext 表，不看维表 | `symbols_from_ext()` | 已废弃的 `kline_fund_daily_ext` 里 308 只被误分类的北交所股票被当成"基金"，纳入待补清单 |
| **C** | LGDB 回报不校验裸码，直接取 `d[0]` | `fetch_day()` | 该接口会回整个市场；一只非 ETF 进入 tasks，同批次就带出全市场帧，全部写进 ETF 表 |

**关键证据（推翻"从 kline_daily 复制"的初判）**：污染行的 `volume` 恰好比 `kline_daily` **多 1 手**，且 2193 行全部如此——这是 LGDB 侧 `round(股/100)` 与 fuyao 侧 `floor(股/100)` 的指纹。实测 LGDB `日k:600519:20261023` 返 `volume=5,768,600 股` → `round` = 57,686（污染值），`floor` = 57,685（`kline_daily` 值）。**数据是 LGDB 直接写进来的，不是复制的。**

#### 修复（2026-11-02）

| 层 | 改动 |
| :--- | :--- |
| 代码 A | 抽 `bare_code_to_symbol()`，**北交所判断排最前**，与其余 5 个 lgdb 脚本统一判据 |
| 代码 B | `symbols_from_ext()` 改为 `ext symbol ∩ instruments_etf 维表`；维表缺失时返回空（宁可空手而归） |
| 代码 C | `fetch_day()` 返回 `(回报裸码, 行)`；`run()` 校验裸码必须等于请求的那个，不符即丢弃并计数 |
| 代码 C+ | `write_into()` 新增 `allowed` 白名单：写入前过滤，**并清除既有分区里的非白名单行**（keep="first" 语义下只"不写新污染"永远修不掉旧污染） |
| 数据 | `backend/scripts/repair_etf_daily_pollution.py` 重跑 4 天；`kline_etf_enriched` 同步重算 |
| 守卫 | `tests/test_etf_daily_no_stock_pollution.py` 21 例：后缀参数化、维表交集、白名单过滤、清除旧污染、**生产数据全表守卫（>5000 行即 FAIL）** |

**修复后验证**：4 个分区 2088/2081/2089/2172 行，股票 0、`920xxx` 0、`raw` 与 `enriched` symbol 集一致；`kline_etf_daily` **全表 5450 分区零污染**；数据页统计 `symbols` 由 7725 → **2200**（= 全历史出现过的 ETF/LOF，全部落在当前 2267 只维表内）。

**判据**（快速自检，无需读全表）：

```bash
backend/.venv/bin/python - <<'PY'
import polars as pl, glob, os
root="data"
for d in sorted(glob.glob(f"{root}/kline_etf_daily/date=*")):
    n=pl.scan_parquet(os.path.join(d,"part.parquet")).select(pl.len()).collect().item()
    if n>5000: print("异常分区", os.path.basename(d)[5:], n)
PY
```

正常分区 ≤ ~2300 行（= ETF 维表规模）。**>5000 即为污染**。同一判据已固化为上面那个守卫测试，跑 `pytest tests/test_etf_daily_no_stock_pollution.py` 即可。

> ⚠️ 备份：修复前分区在 `data/.backup/etf-daily-repair-20261102-130027/`。

---

## 四·二、eltdx 网关与两张扩展表（2026-11-02 落地）

### 架构：单向，backend 永不 import eltdx

```
eltdx（原生 Mach-O x86_64 .so，Non-Commercial 许可）
    │ import，只在 scripts/trading/.venv
    ▼
scripts/ops/eltdx_gateway.py  →  FastAPI 127.0.0.1:8775（launchd com.tickflow.tsp.eltdx 常驻）
    │ GET 扁平行数组，代码已归一成 600519.SH
    ▼
TSP PullScheduler（读 data/ext_data/<id>/config.json）
    ▼
data/ext_data/ext_limit_board/timeseries/date=*/part.parquet
data/ext_data/ext_market_mood/timeseries/date=*/part.parquet
```

**为什么不能把 eltdx 装进 backend**：原生库是 macOS x86_64（NAS 的 Linux 装不上）、
许可禁止商用、`import` 即连通达信 7709 主站。三条都与交易日历同一理由，见
`scripts/ops/collect_trading_calendar.py` 的模块注释。

**为什么不用 eltdx 自带的 `eltdx-http`**：它的 `to_jsonable` 只导 dataclass 的
`fields()` 不导 `@property`（`full_code`/`change_pct` 拿不到），`/rpc` 用 `(**params)`
关键字绑定，且 `money_flow` 不在 `_API_ROOTS` 里。自己写扁平端点一次把格式、单位、批量补齐。

### 端口 8775 是硬要求（8765 被占）

`127.0.0.1:8765` 已被 Hermes（`hermes_feishu_card.runner`）占用并返回它自己的 `/health`。
改动端口要同步改两处：`com.tickflow.tsp.eltdx.plist` 启动参数、两张表的 `config.json` 里的 `url`。

### 端点契约（全部 GET，返回扁平行数组）

| 端点 | 参数 | 返回 |
| :--- | :--- | :--- |
| `/health` | — | `{"ok":bool,"service":"eltdx-gateway","detail":str}` |
| `/limit-board` | `date=YYYYMMDD`（**必填**） | 当日每标的一行，14 个契约字段 |
| `/market-mood` | `date=YYYYMMDD`（**必填**） | 单行，14 列；`< 2019-10-28` 返 **404** |

**`date` 为什么必填**：`ext_pull._assert_rows_date_if_dated()` 只在 `pull.date_param`
已配置时才校验「返回行的日期 == 目标分区日期」。做成区间端点的话，历史回补会把
当天数据写进历史分区，**且没有任何报错**。实测验证：回补 2026-10-23~10-31 后，
每个分区的 `date` 列只有一个值。

### limit_type 实测三值（不是文档值）

| 值 | 含义 | 2026-10-30 行数 |
| :--- | :--- | :--- |
| 0 | 跌停 `limit_down` | 82 |
| 1 | 涨停 `limit_up` | 47 |
| 3 | 炸板 `broken` | 32 |

上游若新增第 4 种，网关输出 `unknown_<n>` **不丢行**。

### ⚠️ 明细与汇总口径不同：收盘状态 + 覆盖范围不同

**这是使用这两张表前必须知道的口径，否则会把数读错。**

同一天（2026-10-30）两张表给出不同的数：

| 口径 | 涨停 | 跌停 | 炸板 |
| :--- | ---: | ---: | ---: |
| `ext_limit_board` 明细行 | **47** | 82 | 32 |
| `ext_market_mood` 的 summary（N005/N006 + 明细派生） | **49** | 86 | 32 |

2026-11-05 的 54 个交易日实测确认：

- `N005` = 收盘涨停家数（与本地全市场理论价判定 MAE 0.69）；
- `N006` = 收盘跌停家数（MAE 1.07）；
- `N004` 语义未证实（对“盘中触板” MAE 48.94），**不落库、不要使用**；
- `broken` 不是 summary 字段，必须由明细 `count(limit_type==3)` 派生。

**结论**：
- 明细和 summary 都是**收盘状态**；差异来自 coverage/收录范围（2026-10-30 涨停差 2 只、跌停差 4 只），不是“明细是收盘、汇总是全天曾封板”。
- 两者**不能直接相减**；做「今天几只涨停」的统计用 summary 的 `limit_up/limit_down`，做「这只票涨停原因/封单额/连板高度」用明细。
- `ext_market_mood` 的 `limit_up` 已改为 N005、`limit_down` 已改为 N006、`broken` 已改为明细派生；不要再按旧 N004/N005/N006 顺序解释。

> ⚠️ 早期版本的本节曾写「明细只覆盖主板 10% 涨停，漏了创业板/科创板/北交所 13 只」——**该结论已作废**。
> 59 个交易日（2026-08-04~2026-11-02，3887 个涨停次）的覆盖度审计给出实测覆盖率：
> `sh60` 97.0% / `sz00` 95.5% / `sz30` 97.3% / `sh68` 94.5% / `bj` 100%，**合计 96.3%，假阳性 2 只**。
> 各板块覆盖均衡，没有系统性排除任何板块；当时误判的 13 只里有 11 只根本不是涨停（用统一 9.5% 阈值
> 判定，误把 20%/30% 板块的 +11%、+15% 当成涨停）。复核脚本见 `scripts/ops/audit_eltdx_coverage.py`。

### 🚫 不补全剩余 ~3.7% 漏判（已决定，不要再做）

**用户 2026-11-02 拍板：不再为那 3.7% 建第二张表补全。** 本条是防返工记录，后续会话不要再提"补全"方案。

理由（三条，缺一不可）：

1. **覆盖率已够用**：96.3%，且分板块 94.5%~100%，没有哪类标的被系统性丢掉。剩余漏判逐日看是 2~7 只的随机散点，
   属通达信自身收录策略，不是我们这边能修的 bug。
2. **补出来的行是残缺的**：用日K 只能推出「哪天涨停」，推不出 `limit_reason`（涨停原因）、`seal_amount`（封单额）、
   `consecutive_limit_days`（连板高度）—— 这三个字段只有通达信明细有，而它们正是这张表的全部价值。
   补出来的表反而不能用于「为什么涨停」这类分析。
3. **会出现两张涨停表**：查询时必须先判断"该用哪张"，以及"两张的同一只票状态为何不同"。这比缺 3.7% 的代价大得多。

**同样不要再做的**：把 `ext_limit_board` 与日K 推算的涨停名单做"对账告警"级联（会天天告警），
或按板块拆成多张表（`sz30`/`sh68`/`bj` 各一张）。

> 若将来真要做更全的涨停统计，正确做法是**只用汇总表 `ext_market_mood` 的 `limit_up/limit_down`**（全市场口径），
> 而不是去补明细；N004 不可当涨停数使用。


> 实测踩坑记录：第一次核对时误把 `bars.get(count=2)` 返回的「最新两根」当成目标日，
> 得出「47 只里只有 11 只真涨停」的错误结论。`KlineBar` **没有 `date` 字段**，
> 日期在 `time`（带时区的时间戳），必须按时间戳定位目标日，否则会拿今天的数据核对历史。

### 数据边界（回补前必读）

| 端点 | 最早 | 依据 |
| :--- | :--- | :--- |
| `/limit-board` 明细行 | 2015 年（2016-01-04 有 26 行） | 实测 2015-06-01 返 393 行 |
| `/market-mood` 汇总 | **2019-10-28** | 逐日扫 2019-10-08~11-08：10-25 及之前 summary 全空，10-28 起有值 |

往 2019-10-28 之前回补 `ext_market_mood` 会每天一个 404。网关已内置
`MOOD_EARLIEST = 2019-10-28` 守卫，超范围抛 `OutOfRangeError` → HTTP 404
（不是 502，避免回补器误判服务故障去重试）。

**另一个坑**：2016-06-07 曾成功写入一行「只有 `hot2=锂电池`、其余全 null」的残缺数据
（当时网关还没有边界守卫，`summary` 只填了部分键）。已删除。这类残行在
`summary` 部分有效时会静默落库，改边界判断时要留意。

### 两张表的 key 设计

| 表 | `symbol` 列 | 去重键 | 说明 |
| :--- | :--- | :--- | :--- |
| `ext_limit_board` | ✅ 有 | `symbol` | 单日 165 行 / 165 个唯一 symbol，**不塌缩** |
| `ext_market_mood` | ❌ 无（`market_level=true`） | 首列 `date` | 一天一行，首列必须是 `date` |

⚠️ `ext_data.write_ext_parquet()` 的去重键是
`"symbol" if "symbol" in df.columns else df.columns[0]`。
**无 symbol 列时退化成第一列** —— 若首列是 `limit_reason`，同原因的涨停股会被压成一行。
给扩展表加字段时不要动首列。

引擎会自动派生一个 `code` 列（`apply_config_mapping` 末尾），不是配置错误。

### 调度

两张表都配了 `schedule_time`（18:40 / 18:42）+ `schedule_period=daily` +
`schedule_trading_only=true`，由 **TSP 进程内的 PullScheduler** 触发，
**不需要额外的 launchd 定时任务**（launchd 只管网关进程常驻）。

`schedule_trading_only` 只过滤周末，**法定节假日仍会尝试** —— 拉取幂等且失败只记
`last_status`，不影响后续调度。

### 运维命令

```bash
# 网关状态 / 重启
launchctl print gui/$(id -u)/com.tickflow.tsp.eltdx | grep -E 'state|pid'
launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp.eltdx
curl -s http://127.0.0.1:8775/health

# 手工测端点
curl -s "http://127.0.0.1:8775/limit-board?date=20261030" | head -c 400
curl -s "http://127.0.0.1:8775/market-mood?date=20261030"

# 触发一次拉取（管理端点不在开放清单，必须用 cookie tf_session）
#   明文 session 取 data/user_data/auth.json → sessions（值为过期时间戳）
curl -s -X POST -b "tf_session=$SID" \
  "http://127.0.0.1:8888/api/ext-data/ext_limit_board/pull/run"

# 回补（单次上限 120 天）
curl -s -X POST -b "tf_session=$SID" \
  "http://127.0.0.1:8888/api/ext-data/ext_limit_board/backfill?start=2026-09-01&end=2026-10-31"
```

日志：`data/eltdx-gateway.log`（网关自身）、`data/eltdx-gateway-launchd.err`（launchd 层）。

### 已知限制

- 网关**无鉴权**，只监听 `127.0.0.1`。改成 `0.0.0.0` 前必须加 Token，否则同网段可白嫖通达信行情。
- 单进程串行调用（`EltdxSource._lock`）：`TdxClient` 内部单 socket 非线程安全。一天几次的量级不是瓶颈。
- 数据契约测试在 `backend/tests/test_eltdx_gateway_contract.py`（22 例，**全离线**，不打通达信）。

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

- 读：`app/api/s10_premium.py::_load_navs()` —— 2026-11-10 起按偏好
  `fund_nav_source` 分派，默认 **AxData `fund_nav` 表**
  （`services/axdata_fund_nav.py`），为空再回退本地 `data/fund_nav/part.parquet`。
  2026-11-13 起 LGDB `基金净值` 直连已下线，不再是合法取值。
  进程内缓存 600s（净值日内不变）。
  - AxData 侧 `acc_nav` 是**累计净值（元）**，与本表「累计净值涨幅%」同名不同义，
    TSP 读取时显式置空，不透传。
  - AxData 查询层日期为 `YYYYMMDD`，TSP 侧必须归一成 `YYYY-MM-DD` 再判新鲜度。
- 写：`scripts/trading/scripts/collect_nav_morning.py::_write_local_nav()` —— 与 LGDB **双写**，按 `code+date` 去重保最新，用 `tmp.replace()` 原子替换避免读侧读到半个文件。
  AxData 侧由 `axdata/scripts/fund_nav_sync.py` 每交易日 20:30 写入 `data/core/fund_nav.parquet`。
- 上游：eastmoney `https://fund.eastmoney.com/pingzhongdata/<code>.js`，正则 `Data_netWorthTrend`。QDII 净值 T+1 公布，故采集跑在每天 09:10（`tb_nav_morning`）。

**覆盖范围**：两个写入方口径不同，不能混着看。

| 写入方 | 覆盖 | 节奏 |
| :--- | :--- | :--- |
| 旧本地表 `collect_nav_morning.py` | `S8_CODES` 硬编码 **15 只**（`S10_POOL_DEFAULT` 10 只的超集，另多 510300/513030/513520/512890/161716） | 09:13，只写最新一天 |
| AxData `fund_nav_sync.py` | 默认 **S10 池 10 只**；`--all-funds` 覆盖全市场 2,298 只（ETF 1,099 + LOF/封闭 1,199） | 20:30；`--start-date` 可回补到成立日 |

**扩 S10 池要同时改两处**：`S10_POOL_DEFAULT`（页面）与 `fund_nav_sync.DEFAULT_FUND_CODES`（日更），
否则新增标的当日没有净值。全市场回补是一次性动作，**不进 20:30 定时任务**——每日 2,298 次
请求换不来页面收益，S10 只用 10 只。

全市场全历史实测：单只平均 1,455 行，合计约 **334 万行 / 25–30 MB parquet**（7.1 B/行），
8 线程约 55 分钟。回补脚本带 `--batch-size`（分批落盘）与 `--skip-existing`（断点续跑），
中断后重跑只补缺的基金。

**同日不同步是常态，不是缺数**：QDII/跨境标的净值 T+1，境内标的当日出。实测 2026-10-30 那天，**10 只到 10-30、5 只停在 10-29**——停住的全部是跨境：`160723` 嘉实原油LOF、`501225` 全球芯片LOF、`513030` 德国ETF华安、`513100` 纳指ETF国泰、`513290` 纳指生物科技ETF汇添富。

> ⚠️ **判读净值新鲜度必须按 code 分组看，不能取全表 max(date)。** 取 max 会得到「已更新到 10-30」的假象，而 S10 主力标的（501225、160723）实际还停在 T-1。溢价 = (现价 − T-1 净值)/净值，用错日期会让跨境的溢价算偏。

**为什么搬本地**：本地读盘 ~2ms vs LGDB 秒级，且 LGDB 有间歇返空问题。LGDB 现在是「第二副本 + 回退」，不再是唯一存储；2026-11-10 起首选源进一步改为同机 AxData `fund_nav` 表。

---

## 六、行情服务内部机制

**实时行情刷新**（`backend/app/services/quote_service.py`）：

- 后台线程轮询，`interval_s=6`；`get_quotes_compat()` 只覆盖**股票**（`get_enriched_today` 的上游是股票 enriched 表）。
- `etf_symbol_count` **不再恒为 0**：`quote_service.py:964` 按维表分流后赋 `len(etf_records)`，`get_realtime()` 每轮经 `_fetch_etf_realtime_via_bridge()` 追加 ETF 段（见 §一「ETF 实时覆盖三档口径」）。该指标现在反映生产路径 A 口径的实际命中数，**桥抖动时会掉**，不是恒 0。
- `data_integrity` 的收盘定版阈值必须对齐 `quote_service._FINAL_BOUNDARY["close_final"]=15:00`。曾用 15:30 把已定版数据误判成「盘中快照」→ 触发全市场重拉 → 429 限流 + 挤占实时行情。

### 6.1 日K 层列签名漂移（比分钟K更隐蔽，2026-11-02 实测）

`kline_minute` 的 8/9 列问题已修（见下），但**日K 层同样存在列签名分裂，且带列序变化**。读代码时不能假设「分区文件名同构 = 列同构」。

| 表 | 2026-11-06 审计分布 |
| :--- | :--- |
| `kline_daily` | 6492 个历史分区缺 `quote_ts`；另有 3 个分区类型/列序漂移、8 个分区列序漂移。最近 5 个分区未全部通过契约 |
| `kline_etf_daily` | 5444 个历史分区缺 `source`；旧分区有列序漂移；最近 5 个文件中仅 2 个符合契约 |
| `kline_daily_ext` / `kline_etf_daily_ext` | 历史 13/16 列分区仍存在；当前 registry 契约是 17 列（2026-11-06 新增 `ref_close`），最新分区已对齐 |
| `kline_daily_enriched` / `kline_etf_enriched` | 无漂移 |
| `kline_index_daily` | 1990 个历史分区缺 `quote_ts`；另有 19 个分区列序漂移 |
| `kline_index_enriched` | 1990 个历史分区缺 `quote_ts`；当前窄表契约为 12 列，最近分区符合 |

三点必须知道：

1. **不是「多一列」而是「列序变了」**。`kline_daily` 新签名里 `close` 紧随 `symbol`、`date` 沉到最后。polars `concat`/`vstack` **按位置对齐**，把这批与旧分区直接 concat 会静默错列（不报错）。
2. **`volume` dtype 是另一组分裂**，与列序那组**不同源**：`kline_daily` 的 `Int64` 只有 4 个分区（2026-10-22 / 10-26 / 10-27 / 11-02），其余 6496 个是 `Float64`（含同样列序异常的 10-23、10-28~10-30）。两组别混为一谈，归因不同。
3. **读侧统一走 `app/parquet.py` 的 `scan_daily_parquet` / `scan_enriched_parquet`**：它 `missing_columns="insert"` + `extra_columns="ignore"` + 显式 `schema` + `integer_cast="allow-float"`，把上述漂移全部吸收。**绕过它直接 `pl.scan_parquet` 就会踩坑。**

> **列数真源以 `schema_registry.py` + `scripts/ops/schema_audit.py` 为准。** 当前 `kline_daily_ext` / `kline_etf_daily_ext` 的 17 列（含 `ref_close`）是正确契约，不要再裁回 13 列；历史 13/16 列分区属于待治理的 schema 漂移，是否回填见交接文档。

**分钟K三条写入链**（这是 `width 9 vs width 8` 报错的根源）：

| 链 | 列数 | 说明 |
| :--- | :--- | :--- |
| 盘后同步 | 8 列 | 无 `source` |
| 分时缓冲落盘 | 9 列 | 含 `source` |
| 回补脚本 | 视版本 | |

polars 的 `concat`/`vstack` **按位置对齐**（`diagonal` 也只按名不按序），缺列分区一旦被 `_write_minute_partition` 读到旧数据再 concat 就抛错。修复见 `kline_sync.py` 的 `_MINUTE_CANONICAL_COLUMNS` / `_align_minute_columns` / `_read_minute_partition_wide`（缺列识别为残缺→整体重建，不做 null 填充）。

### 6.2 数据自检的真实入口（没有 shallow/deep 参数）

`POST /api/data/integrity/scan` 的请求体是 `IntegrityScanIn`：`lookback_days`（1~366，默认 30）+ `asset_types`（stock/etf/index 子集）。**不接受 shallow/deep 开关**——`integrity_check.run_check()` 内部恒 `deep=True`（逐文件校验日K字段与数值）。

「只看元数据的轻量扫描」是另一条路：直接调 `data_integrity.scan_recent_integrity(deep=False)`，服务内部 `boot_integrity_check` 与 `daily_pipeline` 用的是这条。**API 上不暴露**。判读报告时注意 `GET /api/data/integrity` 返回的是最近一次落盘报告（`data/user_data/integrity_report.json`），不是实时结果。

### 6.3 Schema 契约与健康快照（2026-11-06 新增）

- **新写入真源**：`backend/app/services/schema_registry.py`。日K/ETF/指数/enriched/
  分钟/复权/维表等核心表登记了列名、类型、顺序、主键和写入语义；仓库的
  `_write_daily_partition`、实时 merge、实时 enriched 覆写和精确修补在落盘前
  `normalize_frame()`。缺列补 null、按契约 cast、按规范顺序排列。
- **历史不重写**：registry 只约束新写入；老分区允许缺列/多列/列序漂移，读侧
  继续走 `scan_parquet_compat` / `scan_daily_parquet` 等具名兼容读取。
- **只读审计**：`scripts/ops/schema_audit.py --all --last 5` 打印每张表的 schema
  变体数、缺列、多列、列序和类型差异。默认不因历史漂移返回失败；
  `--fail-on-drift` 只检查最近 N 个文件。
- **健康快照**：`backend/app/services/data_health.py` 计算覆盖、新鲜度、schema
  和跨表 symbol 差集；`GET /api/data/status` 返回 `coverage_ratio`、
  `schema_ok`、`consistency_ok`、`status` 和完整的 `health` 对象。
- **已知缺口**：`docs/known-gaps.yaml`。这里只登记已确认、暂不自动修复的缺口；
  新发生的问题不应写进去，否则会把新事故误当成已接受状态。
  `data_integrity` 按 `table` + 可选 `kind` + `since/until` +
  `symbols`/`symbol_prefixes` 匹配，多品种 issue 必须全部命中；只有
  `status: accepted` 会降级为 accepted（不进修补队列、不计 `repairable_count`、
  不阻断 `assert_usable`），`open`/`closed` 仍按普通问题处理。

---

## 七、更新本文件的时机

以下任一改动后**必须同步本文**：

- [ ] 新增/移除数据源，或改动某类数据的来源（如 ETF 日K 日常增量现由 axdata 写入、历史底仓由 LGDB 回补脚本写入，任一变动都须同步本节）
- [ ] 改动字段口径（单位、复权方式、涨跌幅表示法）
- [ ] 新增/删除本地数据目录，或改变分区规范
- [ ] 改动净值表结构或读写约定
- [ ] 发现新的数据源硬边界（如「某接口不返回某类标的」）
- [ ] **发现新的分区列签名**（列漂移会静默错列，必须登记到 §6.1 的签名表）

**自动兜底**：`docs/agent-facts.yaml` 登记带探针的易变值；`memory_audit.py` 每周一 07:30 自动验活并报告漂移。本文的结构性描述无法自动探活，靠上述清单人工保证。
