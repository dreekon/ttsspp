---
name: tsp-verify-data-source
description: 数据源有没某类数据、或接口返回空/报错时用（含「LGDB 返回空」「ETF 拿不到实时价」「字段量级差 100 倍」「接口 404/400」「某个标的数据是缺的」）。含 fuyao/TickFlow/gtimg/LGDB 五条实测探针、字段口径验证（volume 股手、pre_close、股本）、硬缺口按 source 判真、假成功识别。
whenToUse: （仅前端 UI 展示，不进入模型 catalog；真正的触发词已并入 description）
---

# 验证数据源到底有没有某类数据

## 触发条件

- 要接入新数据（ETF 实时价、板块、两融、资金流…），先确认哪个源真的有
- 页面字段为空 / 全 0 / 全是 null，需要区分「源没有」和「代码错」
- 有人（包括文档、README、上游 skill）说「用 X 源拿 Y」，要核实

**不要**用它判断业务逻辑对错 —— 本 skill 只回答「源里有没有这条数据」。

## 第一原则：先跑探针，别读文档

TSP 踩过两次「文档/上游 skill 说可以，实测不行」：ETF 实时价、TickFlow 实时行情。
**判定必须是一次真实请求的返回值**，不是 README 里的一句话。

顺序很重要：**先查本地已有什么 → 再探外部源**。很多「没数据」其实是本地维表不全
（如 LOF 不在 `instruments_etf` 里），不是源没有。

## 五源已知硬边界（实测锁定，不必再试）

| 源 | 能给 | 硬边界 |
| :--- | :--- | :--- |
| **fuyao**（aicubes.cn） | 股票实时快照 5578 只、股票日K/复权/财务 | **快照只含股票**。`51x/58x/15x/16x`（ETF/LOF）**0 条** |
| **TickFlow**（Free 档） | 日K、复权因子、财务、标的维表 | 实时行情/分钟K 抛 `PermissionError: 免费服务不支持实时行情数据` |
| **gtimg**（qt.gtimg.cn） | ETF/LOF 实时快照、分钟K、股票分钟K | 无 SLA、GBK 编码、`[32]` 是百分数（详见 `docs/data-structure.md`） |
| **LGDB**（10.10.10.15:7899） | 历史日K/分钟K/净值（含 `日k`/`分钟k`/`复权` 等，另有 13 张结构化表定义于 `scripts/trading/scripts/lgdb_schema.py::TABLE_BY_NAME`） | **当日键必然不存在**；单键偶发返空；只支持 get/vals/keys/len |
| **LGDB 适配层**（10.10.10.10:3021） | TSP 实际调的就是这一层，不是直连 `.15:7899` | **必须 POST**；字段名固定 `symbols/start_time/end_time` |

五条边界分别写在 `docs/data-structure.md` §一（fuyao/TickFlow 硬边界）、§二（gtimg 字段口径）、
§三（LGDB 四个坑），改数据源前先读对应那节。

## 探针命令

五条探针（fuyao / TickFlow / gtimg / LGDB 裸接口 / LGDB 适配层 3021）的**完整可复制命令
与实测判据**在 [`references/probes.md`](references/probes.md) —— 先读那个文件再动手。

只需结论时看下表，**不要凭印象直接跑**：

| 探针 | 一条命令的核心 | 判据（什么算通过） |
|---|---|---|
| fuyao 快照覆盖 | `GET /api/a-share/prices/snapshot?offset=0&limit=6000` | 5578 行、ETF-like = **0** |
| TickFlow 实时 | `get_client().quotes.get(symbols=[...])` | 抛 `PermissionError` = 免费档无实时 |
| gtimg 批量 | `GET qt.gtimg.cn/q=<逗号分隔>` | HTTP 200 + 逐行 `len(fields) >= 33`（实测 88） |
| LGDB 裸接口 | `?cmd=len` / `?cmd=keys` / `?cmd=get` | `len` 返整数；当日键返 `[]` 属正常 |
| LGDB 适配层 3021 | **POST** `/minute` + `symbols/start_time/end_time` | 200 + `{"data":[...]}`；GET 会 404 |

**三条最容易踩的判据陷阱**（详证见 references）：

1. **假成功**：gtimg 全无效代码返 HTTP **200** + `v_pv_none_match="1"`（21 B），
   判据必须是**字段数**不是状态码。
2. **方法错 ≠ 服务挂**：3021 用 GET 返 404、字段名错返 400，只有 POST + 正确字段才 200。
3. **有行 ≠ 官方数据**：北交所当日分区数万行看着像补齐，`source` 全是 `intraday_buffer`。

## 三步判定流程

1. **本地有没有**：`ls data/` + 读维表。LOF（`501225`/`160723`）不在
   `instruments_etf`，名称要从 LGDB 日K 行的 `name` 兜底。
2. **源有没有**：跑上面五条探针，**用真实标的代码**（假代码只会得到「假成功」）。
3. **单位对不对**：gtimg 百分数 vs fuyao 小数制；mkline 是「手」、科创板
   `minute/query` 累计量是「股」。混用会差 100 倍（`docs/data-structure.md` §二）。

## 字段口径验证（比「有没有数据」更容易错）

拿到数据后**必须验单位**，否则数对但量级错 100 倍。三条硬结论：

| 项 | 事实 | 一句话验法 |
|---|---|---|
| LGDB volume | **股**，TSP 契约 **手**，须 ÷100 | 同日比 fuyao 日K，应恰 100 倍 |
| LGDB amount | **元**，与 TSP 一致，不换算 | 桥/本地比 中位数应 = 1.000000 |
| `pre_close` | **只在早年错**（2014 年区间未复权），近年 0 异常 | 逐日比 `pre_close` vs 前日 `close`，分早年/近期两组 |
| `total_share`/`float_share` | 错（股本停在除权时点）；但 `total_mv`/`float_mv` 可信 | `total_mv/total_share/close` 恒 ≠ 1 即股本未更新 |

⚠️ **换算函数不统一，别照抄相邻文件**：`plugins/fuyao`、`plugins/tdxquant` 用
`math.floor(股/100)`；`services/lgdb_minute_backfill.py`、`lgdb_daily_ohlcv_backfill.py`、
`lgdb_daily_ext_backfill.py`、`lgdb_backfill_lof_etf.py` 用 `round(股/100)`。
整百股等价，非整百股差 1 手。

完整对照表与可跑的比值验证脚本见 [`references/units.md`](references/units.md)。

## 硬缺口的判真方式：source 列能骗人

**有行 ≠ 有官方数据。** 北交所分钟K 是典型：

- 10-19~10-22 分区 BJ 行数 = **0**
- 10-23（盘中）分区 BJ 行数 = **数万行** ← 看着像缺口被补上了
- 但 `source` 全是 **`intraday_buffer`**（快照合成），不是官方 OHLC

⚠️ **不要写死行数** —— 盘中每次落盘都会增长（实测同一天内 37061 → 40591）。
判据用「**行数 > 0 且 source 只有 intraday_buffer**」这种比例/构成式表达，不要用具体数字。

判真必须**按 source 拆开看**，而不是只数行数：

```bash
backend/.venv/bin/python - <<'EOF'
import polars as pl, collections
df = pl.read_parquet("data/kline_minute/date=2026-10-23/part.parquet")
bj = df.filter(pl.col("symbol").str.ends_with(".BJ"))
print("BJ 行:", bj.height, "| source:", dict(collections.Counter(bj["source"].to_list())))
# 判据: source 里出现 gtimg/lgdb 才算官方数据；只有 intraday_buffer = 快照合成
EOF
```

**北交所三家源全空**（2026-10-23 复测）：gtimg `mkline?param=bj920000,m1,,320` → `m1: []`；
桥 `POST /minute` 对 `920000.BJ` → `{"data": []}`（沪深同参数返 242 根）；
TickFlow Free 档无 `minute` 能力。故 `kline_minute` 只覆盖沪深 5216 只。

## 「假成功」三种形态（最容易误判）

| 形态 | 表现 | 正确判据 |
| :--- | :--- | :--- |
| gtimg 无效代码 | HTTP **200** + `v_pv_none_match="1"` | 字段数 `>= 33`，否则跳过 |
| LGDB 桥失败 | `exit 0` + `{"ok":false}` + 日志「桥接完成」 | 看 `/api/settings/data-sources` 的 `available` |
| 空 DataFrame 正常返回 | 返回空表不抛错 | 断言行数，不只断言「没异常」 |

## 常见错误

| 症状 | 原因 |
| :--- | :--- |
| 拿到乱码的名称 | gtimg 未按 GBK 解码 |
| 涨跌幅放大 100 倍 | gtimg `[32]` 当小数用了 |
| 某只 ETF 名称是 null | LOF 不在 `instruments_etf`，需 LGDB 兜底 |
| LGDB 返回 `[]` 且重试 3 次 | 硬拼了当日键 |
| TickFlow 报 PermissionError | Free 档；这是能力边界不是配置错误 |
| 探针在本机跑通但服务里失败 | 服务由 launchd 托管，HOME/PATH 不完整，路径要 `expanduser` |
| 3021 返 404 就断定桥死了 | 用了 GET；必须 POST |
| 3021 返 400 Missing required fields | 字段名错，要 `symbols/start_time/end_time` |
| 某个标的数对但量级差 100 倍 | volume 股/手没换算，或照抄了相邻文件的 floor/round |
| 以为缺口补上了（有行数） | 没看 `source`，可能是 `intraday_buffer` 合成 |

## 查接口 401 时先复用会话，别重新 login

验证「页面字段为什么空」常需要调 `/api/*`，但未登录一律 401。
**不要反复试密码** —— 失败 5 次按 IP 锁 5 分钟。直接复用已登录会话：

```bash
cd ~/projects/tsp && TOK=$(python3 -c "
import json,time
d=json.load(open('data/user_data/auth.json'))['sessions']
now=time.time(); print([k for k,v in d.items() if v>now][-1])
") && curl -s -b "tf_session=$TOK" http://127.0.0.1:8888/api/settings/data-sources | head -c 400
```

`sessions` 是 `{token: expire_ts}` 字典，取未过期的任一即可。

## 边界

- 本 skill 只读。确认源有数据后要改代码，走正常的二开流程（备份 → 改 → 跑测试 → 重启）
- 判定结果**必须回写** `docs/data-structure.md` 的「数据源分工」与「硬边界」两节，
  否则下一个人还要重跑一遍探针
