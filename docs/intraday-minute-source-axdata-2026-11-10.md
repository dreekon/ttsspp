# 盘中分钟落盘取数源切到 AxData `minute_live`（2026-11-10）

> 变更类型：L3 源码接线 + 新增偏好键。可**纯配置回滚**，不需要改代码。
> 影响面：只有 `intraday_persist` 的**取数**。落盘表、写入函数、ETF 日K/enriched
> 聚合链路、读取端（canonical 优先 + live 补缺）语义**全部不变**。

## 1. 为什么改

`intraday_persist` 每 300s 跑一轮，原来直连 `qt.gtimg.cn` 逐只拉 5 分钟 K：
7330 只 × 40 线程 ≈ **4~5 分钟/轮**，几乎跑满 300s 间隔。后果：

- 一轮还没跑完下一轮就该起了，抖动直接变成数据空洞；
- ETF/北交所覆盖率差（gtimg `mkline` 对部分代码返 `m1: []`）；
- 每轮 7330 次外网请求，源端限频/抖动都会放大成落盘缺口。

AxData 已经把同一份腾讯分钟数据按 300s 落进本地 `minute_live` 表。既然数据
同源、口径一致，TSP 没必要再自己逐只拉一遍。

## 2. 改了什么

| 文件 | 改动 |
| :--- | :--- |
| `backend/app/services/intraday_persist.py` | 新增 `_fetch_axdata_rows()`：按 300 只/块、5 线程并发查 `minute_live`（显式 `limit=100000`，`count >= limit` 判截断），走 `mapping.minute_from_rows` 归一；`_fetch()` 改为 axdata 主源 → 未覆盖标的回落 gtimg → 仍失败的走 buffer 兜底。`source_stat` 按行内 `source` 列分桶，返回体新增 `fetch_source` / `fetch_stat`。 |
| `backend/app/plugins/axdata/mapping.py` | `minute_from_rows()` 向量化：代码/时间归一只对**去重后的键**做（≤300 码 / ≤241 组），再用 `replace_strict` 映射回全表；`vol_unit` 校验与丢弃规则原样保留。实测 20,243 行从 0.37s → 0.041s，输出与逐行实现 `equals()` 逐位一致。 |
| `backend/app/services/preferences.py` | 新增 `INTRADAY_MINUTE_SOURCES = ("axdata", "gtimg")`、`get_intraday_minute_source()`（默认 `axdata`）、`set_realtime_monitor_config` 分支（非法值拒绝写入）、`get_realtime_monitor_config` 回显。 |
| `backend/app/api/settings.py` | `RealtimeMonitorConfigIn` 增加 `intraday_minute_source`；`GET /preferences` 回显该键。 |
| `backend/app/plugins/axdata/client.py` | `query()` 的 `limit` 改为 `int | None`；`None` 时不写 `limit` 字段（源端不限行）。 |
| `backend/tests/test_intraday_persist_etf.py` | 历史用例固定走 gtimg 语义；新增 axdata 主源、缺失回落、整体故障回落、`minute_live` 查询参数 4 组用例。 |

落盘目标仍是 `kline_minute_live` / `kline_etf_minute_live`（本仓 2026-11-07
`d319ece8` 自建的盘中层）；canonical `kline_minute` / `kline_etf_minute` 是上游
原生分表（v0.1.60 `d832d8ed` 引入），盘中不写，盘后由回补/官方同步发布。

## 3. 实测数据（2026-11-10）

| 项 | axdata 路径 | 旧 gtimg 路径 |
| :--- | :--- | :--- |
| 单轮耗时（取数） | **≈35s**（股票 5891 只 25s + ETF 2250 只 10s） | 4~5 分钟（7330 只 / 40 线程） |
| 单轮耗时（端到端） | **≈52s**（含落盘、ETF 日K/enriched 聚合） | 4~5 分钟（取数占绝大部分） |
| 请求数 | 20 次本地 HTTP（股票）+ 8 次（ETF） | 7330 次公网请求 |
| 股票覆盖 | 5520 / 5574（缺 54，其中 49 只仅 buffer） | — |
| ETF 覆盖 | 2030 / 2153（缺 123，回落 gtimg） | — |
| 逐位一致性 | 11-09、6 只、1205 根重叠 bar：close/volume/amount **max_rel = 0.000000** | 基准 |
| 数据量一致性 | 股票 1,255,287 行 / 5212 只，与切换前逐位相同 | 基准 |
| 新鲜度 | axdata 14:36 vs TSP 14:38（TSP 反而略新） | — |

已知口径/缺口（与切换前一致，不是本次引入）：

- `vol_unit` 恒为 `lot`（手），与 `tencent_minute` / `tencent_snapshot` 同口径；
- 每标的 241 根，**缺 13:00 那一根**，与本地 live 表历史表现一致；
- 不含指数；北交所分钟源端无数据，仍靠 gtimg / buffer；
- `minute_live` 首日 2026-11-09（axdata commit `e856571`），**只能替代当日写入，
  不能替代历史回补**；axdata 侧无 retention/prune，永久累积（约 22~28 MB/天）。

### 3.1 `minute_live` 的文件形态：日内 241 个分片，盘后合并成 1 个

这不是保留策略，是 AxData 的**写入策略**（`axdata_core/intraday_live.py`）：

| 时段 | 目录内容 |
| :--- | :--- |
| 连续竞价中 | `trade_date=YYYYMMDD/HHMM.parquet`，**每分钟一个文件**（09:30…15:00 共 241 个） |
| 收盘后 | `trade_date=YYYYMMDD/part-0.parquet`，分片合并成**单文件**后删除分片 |

为什么这么设计：盘中每次 flush 只写「这一分钟」，不必重写全天；收盘后分片只剩
读开销（241 个 footer/查询），合并回单文件。合并是原子写 + 校验行数后才删分片，
失败下一轮重试。

对 TSP 的影响：

- 读取端 `glob` 整个分区目录，**两种形态都读得到**，不需要分支判断；
- 日内一次查询要打开 241 个文件，`HTTP + JSON` 的固定开销更高；实测把当天
  分片重放成本地目录后全量扫描仍需 0.85~1.43s（DuckDB 侧不是瓶颈，瓶颈在
  150 万行 JSON 序列化）；
- 合并窗口内 `part-0.parquet` 与残留分片可能同时存在，但 AxData 保证「原子写入 +
  先写后删」，且分片行会被合并去重，**不会重复计数**。

## 4. 怎么切

偏好键 `intraday_minute_source`，两个合法值：

- `axdata`（默认）：读 AxData `minute_live`，未覆盖标的自动回落 gtimg；
- `gtimg`：完全恢复 2026-11-10 之前的旧行为（不查 axdata）。

写偏好（需登录 cookie）：

```bash
curl -fsS -X PUT http://127.0.0.1:8888/api/settings/preferences/realtime-monitor \
  -H 'Content-Type: application/json' -b "tf_session=$TOKEN" \
  -d '{"intraday_minute_source":"gtimg"}'
```

读回显（确认生效）：

```bash
curl -fsS http://127.0.0.1:8888/api/settings/preferences -b "tf_session=$TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["intraday_minute_source"])'
```

偏好存于 `data/user_data/preferences.json`，键缺失时按 `axdata` 处理。
非法值不会写盘（只记 warning），避免「看起来改了、实际回退默认」。

## 5. 怎么回滚

**回滚不需要改代码、不需要重启服务**（偏好每轮读取）：

1. 把 `intraday_minute_source` 设为 `gtimg`（见上），下一轮 300s tick 即生效；
2. 若 AxData 服务本身故障、接口也调不通：直接编辑
   `data/user_data/preferences.json` 把该键改成 `gtimg`（服务会重读）；
3. 若要彻底移除该能力：`git revert` 本次提交即可 —— 旧路径代码（`_fetch_gtimg_rows`）
   全程保留，从未删除。

回滚后不需要清理数据：两种来源写的是同一张表、同一 schema，行内 `source`
列会标 `axdata` / `gtimg`，历史行不受影响。

## 6. 排障入口

| 现象 | 看哪里 |
| :--- | :--- |
| 本轮用了哪个源 | `data/tsp-stderr.log` 搜 `axdata 股票 分钟拉取` / `股票 axdata 落盘`；返回体 `fetch_source` / `fetch_stat` |
| axdata 未覆盖哪些代码 | 日志 `axdata <label> 未覆盖 N 只, 回落 gtimg 补缺`；随后 `gtimg <label> 失败标的` |
| 整轮回落 | 日志 `axdata <label> 分钟取数失败, 整轮回落 gtimg`（AxData 服务不可用） |
| 数据对不对 | `cd /Users/admin/projects/axdata && python scripts/reconcile_minute_live.py --date 20261110`（只读对账） |
| 单块失败 / 截断 | 日志 `axdata minute_live 块失败 (300 只), 回落 gtimg`（单块异常或返回行数触顶 10 万） |

## 7. 已知风险

- **新鲜度耦合**：`minute_live` 由 AxData 自己 300s 一轮采集，TSP 300s 一轮读取，
  最坏情况下数据滞后约 5~10 分钟（实测两端基本同步，TSP 不落后）。要求更高频
  需先调 AxData `MINUTE_SOURCE_INTERVAL_SECONDS`（`apps/api/intraday_routes.py`）。
- **单点依赖**：AxData 挂了会整轮回落 gtimg，即恢复 4~5 分钟/轮，但不会丢数据。
- **`limit` 必须显式传**：源端 Pydantic 默认 `limit=1000`，**省略字段**会静默只回
  1000 行。2026-11-10 端到端实测踩到过（每股只剩 2.7 根、表面成功）。现在固定传
  `100000` 并用 `count >= limit` 判截断，触顶整块回落 gtimg。
- **不要放大块大小**：300 只 × 242 根 = 72,600 行（余量 27%）。400 只/块到 96,800 行，
  一旦上游多一根（如补 09:25 竞价根）就会触顶。
- **并发不是越大越好**：AxData 是单进程 FastAPI + DuckDB，实测 2 线程 55s / 3 线程 45s /
  4 线程 24s / 5 线程 22s / 6 线程 23s，5 是拐点。
