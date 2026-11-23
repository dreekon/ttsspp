---
name: tsp-verify-data-source
description: 数据源有没某类数据、接口返回空/报错、或某标的该归股票还是 ETF 时用（含「接口返回空」「ETF 拿不到实时价」「字段量级差 100 倍」「接口 404/400」「LOF 名称不显示」「这个代码算什么资产」）。含 AxData/gtimg/fuyao 实测探针、资产分类只看维表、字段口径验证（volume 股手、pre_close、股本）、硬缺口按 source 判真。**LGDB 已于 2026-11-22 下线**，仅两融仍依赖它。
whenToUse: （仅前端 UI 展示，不进入模型 catalog；真正的触发词已并入 description）
---

# 验证数据源到底有没有某类数据

## 触发条件

- 接入新数据前，先确认哪个源真的有
- 页面字段为空/全 0/null，区分「源没有」与「代码错」
- 有人（含文档、README、上游 skill）说「用 X 源拿 Y」，要核实
- 某标的该归股票还是 ETF；两融（唯一仍依赖 LGDB 的数据）取不到

**不要**用它判断业务逻辑对错 —— 本 skill 只回答「源里有没有这条数据」。

> ⚠️ **2026-11-22：LGDB 已下线**。本 skill 下文凡提到 LGDB 的探针与口径，**只对两融
> （`daily_margin`）仍然适用**；其余数据面（日K/复权/分钟K/净值/板块/情绪/龙虎榜/涨停）
> 一律查 AxData（`127.0.0.1:8666`）与本地 ext 表。LGDB 读服务当前不可达，
> 探 7899 返 Connection refused 是**预期**，不代表同步期。

## 第一原则：先跑探针，别读文档

TSP 踩过两次「文档/上游 skill 说可以，实测不行」：ETF 实时价、TickFlow 实时行情。
**判定必须是一次真实请求的返回值**，不是 README 里的一句话。

顺序很重要：**先查本地已有什么 → 再探外部源**。很多「没数据」其实是本地维表不全
（如 LOF 不在 `instruments_etf` 里），不是源没有。

## 各源已知硬边界（实测锁定，不必再试）

| 源 | 能给 | 硬边界 |
| :--- | :--- | :--- |
| **fuyao**（aicubes.cn） | 股票实时快照 5578 只、日K/复权/财务 | **快照只含股票**，ETF/LOF 段 0 条 |
| **TickFlow**（Free 档） | 日K、复权因子、财务、维表 | 实时/分钟K 抛 `PermissionError: 免费服务不支持实时行情数据` |
| **gtimg**（qt.gtimg.cn） | ETF/LOF 实时快照、分钟K | 无 SLA、GBK 编码、`[32]` 是百分数 |
| **AxData**（`127.0.0.1:8666`，**现行主源**） | 日K/指数日K/复权/分钟K/净值/情绪/龙虎榜/涨停/五档/财务 | `/v1/query` 的 `limit` 默认 1000 需显式抬；`trade_date` 形如 `20261110`；`vol` 已是手 |
| ~~**LGDB**（`.15:7899`）~~ **2026-11-22 下线** | ~~历史日K/分钟K/净值~~ | 端点已不可达。**唯两融 `daily_margin` 仍需它** |
| ~~**LGDB 适配层**（`.10:3021`）~~ **已停用** | ~~TSP 实际调的这一层~~ | 与 LGDB 一并下线 |

细节见 `docs/data-structure.md` §一~§三（改数据源前先读对应那节）。

## 探针命令

各源探针（fuyao / TickFlow / gtimg / AxData；LGDB 两条仅存档）的**完整可复制命令
与实测判据**在 [`references/probes.md`](references/probes.md) —— 先读那个文件再动手。

只需结论时看下表，**不要凭印象直接跑**：

| 探针 | 判据（通过条件） |
|---|---|
| fuyao 快照覆盖 | 5578 行、ETF-like = **0** |
| TickFlow 实时 | 抛 `PermissionError` = 免费档无实时 |
| gtimg 批量 | 200 + 逐行 `len(fields) >= 33`（实测 88） |
| LGDB 裸接口 | `len` 返整数；当日键返 `[]` 属正常 |
| LGDB 适配层 3021 | **POST** 200 + `{"data":[...]}`；GET 返 404 |

**三条最容易踩的判据陷阱**（详证见 references）：

1. **假成功**：gtimg 全无效代码返 HTTP **200** + `v_pv_none_match="1"`（21 B）→ 判据看**字段数**非状态码。
2. **方法错 ≠ 服务挂**：3021 用 GET 返 404、字段名错返 400，只有 POST + 正确字段才 200。
3. **有行 ≠ 官方数据**：北交所当日分区数万行看着像补齐，`source` 全是 `intraday_buffer`。

## 资产分类：看维表，不看代码段

TSP 的分类**只由维表决定**（`repository.py::resolve_asset_type`）：在 `instruments_etf` 内 → `etf`，
在 `instruments_index` 内 → `index`，否则 → `stock`。所以「LOF 算股票还是 ETF」= **维表里有没有它**。

| 维表 | 行数 | 决定 |
|---|---|---|
| `data/instruments/instruments.parquet` | 沪深京股票 | 默认 `stock` |
| `data/instruments_etf/instruments_etf.parquet` | 纯 ETF + 手工并入的 LOF/REIT | 在此表内 → `etf` |
| `data/instruments_index/instruments_index.parquet` | 指数 | 在此表内 → `index` |

（行数每天变，别写死；要数量就现场 `pl.read_parquet(...).height`。表内是否含 LOF 才是关键判据。）

判定某标的归类：`pl.read_parquet('data/instruments_etf/instruments_etf.parquet')` 查 symbol 是否在内。
名称都在维表的 `name` 列；只有维表里没有的（LOF 曾是例外）才需去 LGDB 取 —— **只有直连 `.15:7899` 的
`cmd=get` 才带 `name`，走适配层 3021 不返回**，且必须带重试（偶发空 body）。

**交易期间的分钟K 走实时**：股票与 ETF/LOF 同一条 gtimg 链路。别用「根数阈值」区分低流动性与停牌
（停牌标的近期根数也少），可靠信号是**日K 有无**。详见 [`references/classification.md`](references/classification.md)。

## LGDB 端点：读服务在 **NAS `10.10.10.10:7899`**，不在 `.15`

2026-11-01 起读服务迁到 NAS。`.15`（Windows 采集机）只做「下载 + 备份」，**它的 7899 常年不启动，
这是设计不是故障**。所以：

- **查数据用 `10.10.10.10:7899`**（这是读服务本体）。**TSP 代码侧 2026-11-14 起已无
  LGDB 直连**：最后 3 个 `lgdb_*.py` 随 AxData 迁移删除，历史数据一律查 AxData
  （`127.0.0.1:8666`）。要核对 LGDB 与 AxData 是否一致时才直连 7899。
- **`.15:7899` 返回 502 / 拒绝连接属预期**，不要据此判读「服务挂了」，也**不要**去启它 ——
  `stockdb-service` 计划任务已删除，`.15` 上没有 7899 的启动入口。
- **NAS 7899 不通才叫故障**：`systemctl is-active stockdb` + `journalctl -u stockdb -n 50 --no-pager`
  （NAS 上是 systemd journal，**没有独立的 `.service.log` 文件**）。同步窗口内 NAS 的 stockdb 会被
  `nas_daily_sync.sh` 短暂停掉（演练约 12 秒），窗口内报 FAIL 属正常。

⚠️ **`ping` 100% 丢包 ≠ 主机挂了** —— Windows 默认禁 ICMP。判活用 TCP：
`nc -z 10.10.10.15 22`（采集机）或 `curl` NAS 的 7899。

**别只看桥 3021 `/health`** —— 桥自身健康不代表上游 7899 活着（2026-10-31 就是桥 200 而 7899 全超时，
表现为 `/api/s10/premium` 卡 60s、日志刷 `S10 动量: LGDB 日k <code> 读取失败 (3 次): timed out`）。

### 大表查询会超过默认超时

`cmd=len&t=日k` 全表实测 **10 秒**（1 亿级键）。用默认 10s 超时会假性失败，
代码里应设 `httpx.Timeout(15.0, read=120.0)`。单只标的查询是毫秒级，不受影响。

## 三步判定流程

1. **本地有没有**：`ls data/` + 查维表（分类见上节，名称在 `name` 列）。
2. **源有没有**：跑 `references/probes.md` 的五条探针，**用真实标的代码**（假代码只会得到「假成功」）。
3. **单位对不对**：见 `references/units.md`（gtimg 百分数 vs fuyao 小数制；volume 股→手）。

## 字段口径验证（比「有没有数据」更容易错）

拿到数据后**必须验单位**，否则数对但量级错 100 倍。三条硬结论：

| 项 | 事实 | 一句话验法 |
|---|---|---|
| LGDB volume | **股**，TSP 契约 **手**，须 ÷100 | 同日比 fuyao 日K，应恰 100 倍 |
| LGDB amount | **元**，与 TSP 一致，不换算 | 桥/本地比 中位数应 = 1.000000 |
| `pre_close` | **只在早年错**（2014 年区间未复权），近年 0 异常 | 逐日比 `pre_close` vs 前日 `close`，分早年/近期两组 |
| `total_share`/`float_share` | 错（股本停在除权时点）；但 `total_mv`/`float_mv` 可信 | `total_mv/total_share/close` 恒 ≠ 1 即股本未更新 |

⚠️ **换算函数不统一，别照抄相邻文件**：`plugins/fuyao`、`plugins/tdxquant` 用
`math.floor(股/100)`；历史上那批 LGDB 回补脚本用 `round(股/100)`（**全部已删除**：
2026-11-13 删 4 个，2026-11-14 删最后 3 个）。
整百股等价，非整百股差 1 手。**AxData 侧不换算**：`daily.vol` 已是手，
`mapping.norm_vol` 只放行 `vol_unit="lot"`，再 ÷100 就是错。

完整对照表与可跑的比值验证脚本见 [`references/units.md`](references/units.md)。

## 硬缺口的判真方式：source 列能骗人

**有行 ≠ 有官方数据。** 判据用**构成式**表达（不写死行数，盘中每轮都在涨）：
按 `source` 拆开看 —— `source=axdata` 才是官方日终分钟，只有 `intraday_buffer` = 快照合成。

**北交所分钟：axdata 有，gtimg/桥没有。** gtimg `mkline?param=bj920000,m1,,320` → `m1: []`；
桥 `POST /minute` 对 `920000.BJ` → `{"data": []}`（沪深同参数返 242 根）；TickFlow Free 无 `minute` 能力。
但 axdata `table=minute` **返回 BJ**（2026-11-20：7,743 个代码 / 356 个 `.BJ`），TSP 同日分区
也是 356 只 BJ / 86,152 行、source 全为 `axdata`。**真实缺口是一段窗口**：2026-01-21~2026-06-30
共 104 个交易日，TSP 与 axdata 源端同时零 BJ 分钟（详见 `docs/known-gaps.yaml`
`bj-minute-missing-2026-11-10`，已改写）。脚本见 [`references/units.md`](references/units.md)。

## 「假成功」三种形态（最容易误判）

| 形态 | 表现 | 正确判据 |
| :--- | :--- | :--- |
| gtimg 无效代码 | HTTP **200** + `v_pv_none_match="1"` | 字段数 `>= 33`，否则跳过 |
| LGDB 桥失败 | `exit 0` + `{"ok":false}` + 日志「桥接完成」 | 看 `/api/settings/data-sources` 的 `available` |
| 空 DataFrame 正常返回 | 返回空表不抛错 | 断言行数，不只断言「没异常」 |

⚠️ 第四种：**有行 ≠ 有官方数据** —— 按 `source` 拆开看（见下节）。

## 常见错误

| 症状 | 原因 |
| :--- | :--- |
| 拿到乱码的名称 | gtimg 未按 GBK 解码 |
| 涨跌幅放大 100 倍 | gtimg `[32]` 当小数用了 |
| 某只 LOF 名称是 null | 不在 `instruments_etf`；补名走 LGDB `cmd=get`（带重试） |
| LGDB 返回 `[]` 且重试 3 次 | 硬拼了当日键 |
| TickFlow 报 PermissionError | Free 档；能力边界非配置错误 |
| 3021 返 404 就断定桥死了 | 用了 GET；必须 POST |
| 3021 返 400 Missing required fields | 字段名错，要 `symbols/start_time/end_time` |
| 数对但量级差 100 倍 | volume 股/手没换算，或照抄了相邻文件的 floor/round |
| 以为缺口补上了（有行数） | 没看 `source`，可能是 `intraday_buffer` 合成 |
| 探针本机跑通但服务里失败 | launchd 托管，HOME/PATH 不完整，路径要 `expanduser` |

## 查接口 401 时先复用会话，别重新 login

未登录调 `/api/*` 一律 401（不是故障）。**别反复试密码** —— 失败 5 次按 IP 锁 5 分钟。
直接复用 `data/user_data/auth.json` 的 `sessions`（`{token: expire_ts}`）作 `tf_session` cookie，
完整命令见 [`references/session.md`](references/session.md)。

## 边界

- 本 skill 只读。确认源有数据后要改代码，走正常的二开流程（备份 → 改 → 跑测试 → 重启）
- 判定结果**必须回写** `docs/data-structure.md` 的「数据源分工」与「硬边界」两节，
  否则下一个人还要重跑一遍探针
