# ETF 日K/分钟K 缺口治理待办（2026-11-10）

本文只记录**已实测确认**的事实与待办，不含推测。所有数字都可复现，
复现命令见各节末尾。范围：TSP `data/kline_etf_daily`、`kline_etf_enriched`、
`kline_etf_minute`；源侧对应 axdata `data/core/table=daily|minute`。

## 0. 一句话结论

**分钟K 可以补，而且比日K 更全；但分钟聚合出来的 open 与 LGDB 日K 口径不同，
不能直接拿来当 canonical 日K。日K 的正解是用 axdata 内置 TDX 日K 补。**

## 1. 源能力实测（axdata，2026-11-10）

axdata 内置的 TDX 源就是 eltdx 的继任实现（`README.md:37`：“本项目前身为
`eltdx`”），实现为 `packages/axdata-source-tdx/src/axdata_source_tdx/_tdx_wire/`，
**纯 Python、无原生库、无单独 venv**。provider `axdata.source.tdx_external`
状态 enabled，服务 `127.0.0.1:8666`。

| 接口 | 用途 | 回溯深度 | 是否入库 |
| :--- | :--- | :--- | :--- |
| `stock_kline_daily_tdx` | 日K | 单只到上市日（508001 实测 1307 根） | 可（collector 存在） |
| `stock_kline_minute_tdx` | 1 分钟K | 单次约 97 个交易日（508001: 2026-06-18 起） | 否（`collection.supported=False`） |
| `etf_kline_tdx` | ETF K 线 | 1m 单次仅 ~800 根；`count>800` 报 `truncated kline time field` | 否 |

**代码表陷阱**：`stock_codes_tdx`（5580 只）与 `etf_codes_tdx`（1929 只）
**都不含 508/180**。若用 TDX 代码表生成标的池，会静默漏掉这 86 只。
标的池必须取维表（`stock_basic_exchange` / `instruments_etf`，各有 86 只）。
`fund_codes_tdx` 当前报 `TDX extended-market cache was not found. Pass tdx_root.`

## 2. 覆盖实测：缺口能被 TDX 补到什么程度

以 TSP 自检报告的 10 个 flag 日为基准，对 201 个去重标的逐日查 TDX 日K：

| 日期 | 丢 | TDX 有 | TDX 无 | 判定 |
| :--- | ---: | ---: | ---: | :--- |
| 2026-09-10 | 34 | 0 | 34 | 当日无成交（非丢数） |
| 2026-09-23 | 26 | 1 | 25 | 1 只可补 |
| 2026-09-24 | 23 | 0 | 23 | 当日无成交 |
| 2026-09-29 | 29 | 1 | 28 | 1 只可补 |
| **2026-10-08** | **91** | **80** | 11 | **80 只真缺口，全部可补** |
| 2026-10-19 | 22 | 0 | 22 | 当日无成交 |
| 2026-10-21 | 24 | 2 | 22 | 2 只可补 |
| **2026-10-27** | **105** | **83** | 22 | **83 只真缺口，全部可补** |
| 2026-10-29 | 22 | 0 | 22 | 当日无成交 |
| 2026-11-09 | 22 | 2 | 20 | 2 只可补 |

**关键区分**：自检的 `symbol_regression` 只比相邻交易日，把“当天没成交所以没有
bar”和“源端丢数”混在一起报。TDX 独立验证后，10 天里有 5 天（09-10、09-24、
10-19、10-29、大部分 11-09）是**正常无成交**，不需要补也不能补。

真缺口码段分布（只列可补部分）：

| 日期 | 可补 | 码段 |
| :--- | ---: | :--- |
| 2026-10-08 | 80 | 508×57, 180×23 |
| 2026-10-27 | 83 | 508×57, 180×23, 511×3 |
| 其余零散 | 6 | 512×1, 563×1, 511×2, 511×1, 515×1 |

## 3. 维度对比：LGDB vs TDX

### 3.1 日K

| 列 | LGDB `daily`（26 列） | TDX `stock_kline_daily_tdx`（12 列） |
| :--- | :--- | :--- |
| 代码 | `ts_code`（`508001.SH`） | `instrument_id`（同名）+ `symbol`/`tdx_code`/`exchange` |
| 日期 | `trade_date`（`VARCHAR` `YYYYMMDD`） | `trade_time`（ISO datetime，收盘标 15:00） |
| 价 | `open/high/low/close` | 同名 4 列 |
| 量 | `vol`（手，lot） | `volume`（手，lot） |
| 额 | `amount`（元，**按万元取整**） | `amount`（元，**精确值**） |
| 派生 | `pre_close/ref_close/change/pct_chg` | **无** |
| 估值 | `turnover/amplitude/is_st/vol_ratio/pe_ttm/pb` | **无** |
| 股本 | `total_share/float_share/total_mv/float_mv` | **无** |
| 元数据 | `vol_unit='lot'`/`source`/`table` | 无（`period='day'`） |

**结论：TDX 只有 6 个 OHLCV 列可写，其余 20 列必须留空。**

### 3.2 单位与口径对拍（实测）

用 09-30 canonical 中 LGDB 全量 86 只做基准（10-08 可补的 80 只子集结果相同）：

| 项 | 结果 |
| :--- | :--- |
| OHLC 差 > 0.002 | **0 / 86** |
| volume 原值相符 | 40 / 86 |
| `volume=round(tdx.volume)` 后相符 | **86 / 86** |
| amount 原值相符 | 0 / 86 |
| `amount=round(tdx.amount/10000)*10000` 后相符 | **86 / 86** |

即：**LGDB 的 vol 是整数手、amount 按万元取整；TDX 是精确值。**
写入前必须做这两个取整，否则会污染所有补入行。

### 3.3 分钟K

| 项 | LGDB `minute`（241 根/日） | TDX `stock_kline_minute_tdx`（240 根/日） |
| :--- | :--- | :--- |
| 时间列 | `minute_time`（`HH:MM:SS` 字符串） | `trade_time`（ISO datetime） |
| 根数 | 241（含 `09:30` 与 `13:00`） | 240（**无 `09:30`，无 `13:00`**） |
| vol/amount 单位 | 手 / 元 | 手 / 元（**分钟级 amount 未取整，与 LGDB 一致**） |
| 逐根 OHLC 一致 | — | 240 根共同部分：close 差 2 根、high 差 8、low 差 20、**open 差 60** |

**open 语义差异（重要）**：LGDB 分钟根的 `open` 是“上一根收盘价”（前收填充），
TDX 的 `open` 是“该分钟内第一笔成交价”。例：508000 @ 10-15 09:35，
LGDB `open=1.894`（= 09:34 close），TDX `open=1.878`（真实首笔）。
`vol`/`amount` 逐根完全一致（240/240）。

## 4. 分钟K 能不能补日K：能，但有 open 陷阱

用 TDX 分钟聚合（O=首根 open，H=max，L=min，C=末根 close，V/A=sum）对拍：

| 标的 | 聚合结果 | LGDB 日K | 差异 |
| :--- | :--- | :--- | :--- |
| 508000 @ 10-15 | O 1.894 / H 1.910 / L 1.878 / C 1.904 / V 37125 / A 7,040,993 | O **1.889** / 1.910 / 1.878 / 1.904 / 37125 / 7,040,000 | **open 差 0.005**，其余全对 |

原因：LGDB 日K 的 `open` 取**集合竞价成交价**（09:25），而分钟根从 09:30 起，
拿不到竞价那一笔。这与 `intraday_persist._aggregate_minute_to_daily` 注释里
写的“差异来源: 官方日K 含 09:25 集合竞价极值”一致。

**所以：**

- 补 **分钟表** → TDX 分钟完全可用（vol/amount 逐根一致），只需补 `09:30`/`13:00`
  两根的空壳（vol=0, amount=0, OHLC=前收）以对齐 241 根约定
- 补 **日K** → 不要用分钟聚合；直接用 TDX 日K（open 正确，且已含竞价）

## 5. 幽灵行污染（必须先修，否则聚合永远脏）

### 5.1 根因（2026-11-10 定位并修复）

根因不在聚合，而在 `backend/app/services/gtimg_minute.py::fetch_minute_amounts`
的累计额差分：

```python
# 旧实现（错误）
delta = cum_amt - prev_amt if (prev_min is not None and cum_amt >= prev_amt) else cum_amt
```

`minute/query` 的累计额理论上单调不减，但实测会因源端撮合/快照修正出现**末位回退**：

    562970.SH @ 2026-11-10: 11:29 累计 32,554,930.30 → 11:30 累计 32,554,913.00

旧代码把"回退"当成"跨日重置"，于是 `else cum_amt` 把**整日累计额**写成该分钟
成交额 → 11:30 那根 = 3,255 万 → 聚合求和后日K 金额放大两个数量级。

修法：回退分钟记 0（无法从累计值反推真实单分钟额），基准跟到新累计值。
实测修复后 562970.SH 11:30 由 32,554,913 变为 0，11:29 的 45,546 保留。

### 5.2 现象（修复前的存量数据）

`kline_etf_minute` 存在 `volume=0 且 amount>0` 的行，其 amount 是**当日累计
成交额快照**，不是该分钟成交额：

| 证据 | 数值 |
| :--- | :--- |
| 518850.SH @ 11-06 15:00 | `volume=0, amount=691,608,322`；当日正量累计到 14:59 = `691,608,556` |
| 159001.SZ @ 11-06 11:14 | `volume=0, amount=418,810,347`；当日正量累计到 11:13 = `418,810,347` |
| 11-06 幽灵行 | 120 条 / 86 只 / 合计 21.1 亿元；其中 60 条与累计值逐位相等 |
| 11-10 508001 验证 | 全量 sum(amount)=2,154,184；仅正量=636,442；TDX 日K=641,384 → **仅正量差 0.8%，全量差 236%** |

`backend/app/services/intraday_persist.py:77` `_aggregate_minute_to_daily`
原先直接 `pl.col("amount").sum()`，把这些累计快照累加 → 日K 金额虚高。
实测 10-23~11-09 每日金额高估 0.14~0.50 亿元，OHLC 有 5~17 只/日偏差。

**第二道防线**（已改）：`amount` 只累加 `volume>0` 的行。即使上游再出现异常
数据，也不会污染日K。

## 5.3 绝对覆盖审计结果（2026-11-10 实跑）

`scripts/ops/audit_etf_daily_coverage.py --start 2026-09-01 --end 2026-11-09`

    期望品种(维表 is_tradable): 2250
    合计: 真缺口 1085 行 / 无成交 3608 行 / 未验证 176 行

关键对比 —— **自检只报 10 天，绝对覆盖审计发现真缺口横跨 37 天**：

| 口径 | 结果 |
| :--- | :--- |
| TSP 自检 `symbol_regression` | 10 天 flag，其中 5 天是"无成交"误报 |
| 绝对覆盖 + TDX 三态判定 | 37 天有真缺口，合计 1085 行；3608 行是正常无成交 |

真缺口构成：

| 码段 | 行数 | 说明 |
| :--- | ---: | :--- |
| 508 | 684 | 12 天 × 57 只 |
| 180 | 276 | 12 天 × 23 只 |
| 162/166/161/160 | 105 | 零散 LOF，axdata **有**数据但 TSP 漏同步 |
| 511/515/516/512/563/560/501 | 20 | 货币 ETF 等 |

**注意 106 行 LOF 的特殊性**：它们在 axdata `daily` 里**有**数据，只是 TSP
没同步进来（同步窗口/断点问题），与 979 行"axdata 本身缺"性质不同。

`unverified` 176 行全部来自 4 只新上市 ETF
（561973.SH / 562203.SH / 562403.SH / 562423.SH），TDX 也查不到对应日期，
保守判为未验证，不补。

## 6. 待办清单

> **2026-11-11 状态复核**（逐条实测，不转述）：T4 已 `--apply` 且 `T5` 已重算 ——
> `kline_etf_daily` 在 09-01~11-09 有 **1,085 行 `source='tdx'`（36 天）**，
> 与计划的 1085 行逐行对上；`after3.json` 的 `real_gap_rows = 0`。
> 剩余未做项见各条目的勾选状态。
>
> **2026-11-12 补正**：日K 侧的 1,085 行是干净的（上面结论不变），但**ext 侧没跟上** ——
> 同一天查 `kline_etf_daily_ext`，508/180 缺 **1,858 行 / 23 天**，另有 3 天整日缺 ext 分区、
> 76 只 TDX 行越界写进 ext。T6 已按实测重写为 T6.1~T6.3。**「日K 补完了」不等于「ext 补完了」**，
> 这是本轮最容易漏掉的一步。

### P0（阻断性，先做）

- [x] **T1** 修 `_aggregate_minute_to_daily`：`amount` 改为只累加 `volume>0` 的行。
      已改 `backend/app/services/intraday_persist.py`。
      回归：`test_aggregate_ignores_amount_of_zero_volume_rows`、
      `test_aggregate_amount_matches_tdx_within_one_percent`。
- [x] **T2** 修 `gtimg_minute.fetch_minute_amounts` 的累计额回退（**真正根因**）。
      旧实现在累计额递减时把整日累计额当成该分钟额（562970.SH @ 11-10 11:30
      落 3,255 万）；改为回退分钟记 0 并把基准跟到新累计值。
      回归：`test_minute_amount_cumulative_rollback_is_zero_not_full_day`、
      `test_minute_amount_cumulative_rollback_resets_baseline`。
- [x] **T3** 新增只读绝对覆盖审计 `scripts/ops/audit_etf_daily_coverage.py`：
      期望集=维表 `is_tradable`，缺失按 TDX 独立源三态判定
      （`real_gap` / `no_trade` / `unverified`），输出 JSON，不写行情数据。

### P1（补数，需用户确认后执行）

- [x] **T4** 新增补数脚本 `scripts/ops/backfill_etf_daily_from_tdx.py`
      （默认 dry-run，`--apply` 才写）。已实测 dry-run：**1085 行全部可取**，
      TDX 无缺失数据。写入前 `volume=round()`、`amount=round(/1e4)*1e4`、
      `source='tdx'`、只补不存在键、先备份。
      2026-11-10 13:22 后已执行 `--apply`：**1,085 行 / 36 天已入库**（`source='tdx'`）。
- [x] **T5** 同步重算 `kline_etf_enriched`（`compute_enriched(hist, factors, instruments=None)`）。
      实测 2026-10-08 enriched 2148 行 = daily 2148 行；10-27 差 3 行、11-09 差 2 行
      （当日盘中写入的尾部差异，非缺口）。
- [ ] **T6** `kline_etf_daily_ext` 的缺口。**原表述是错的，2026-11-12 重写**：
      这条原本写「`pre_close/ref_close/pct_chg/turnover` 这批 REIT/LOF 本来就是 NULL」，
      实测不成立 —— 见下面 T6.1 / T6.2，真正的缺口是**整行缺失**和**列缺失**，不是字段为 NULL。

#### T6.1 508/180 在 ext 里缺 1,858 行（23 个交易日）

2026-11-12 实测（`kline_etf_daily` 左连 `kline_etf_daily_ext`，`(symbol,date)` 键）：

| 项 | 数值 |
| :--- | ---: |
| 508/180 在 `kline_etf_daily` 的行（09-01~11-11） | 3,784 |
| 其中 ext 里**整行没有** | **1,858 行 / 23 天** |
| ext 里存在的 2,098 行，`pre_close` / `pct_chg` 为 NULL | **0** |

所以「这批品种 ext 字段天生为 NULL」是误读。真相分两段：

- **2026-10-08 ~ 11-09（20 天 × 80 只 = 1,600 行）**：这 80 只（508×57 + 180×23）的行情是
  **T4 从 TDX 补进 `kline_etf_daily` 的**（`source='tdx'`），而 `kline_etf_daily_ext` 的
  LGDB 源端本来就没有它们（axdata `daily` 同日也只有 6 只 lgdb 行）。ext 缺的不是字段，是行。
- **2026-10-22 / 10-23 / 11-02（3 天，全部品种）**：`kline_daily_ext` 与 `kline_etf_daily_ext`
  **两个分区目录都不存在**，而 `kline_daily` / `kline_etf_daily` 当天有 7,738 / 7,742 / 7,748 行。
  这不是「源端没数据」——axdata `daily` 这三天分别有 7,592 / 7,595 / 7,595 行，且 ext 列
  零 NULL。`data_health` 的 `_common_day(daily, ext)` 会退回上一个有 ext 的日期，
  所以健康检查**不会**报这三天的 ext 空洞（盲区）。

#### T6.2 ext 表有三代 schema，读端必须 `union_by_name`

| 起始分区 | 列数 | 缺的列 |
| :--- | ---: | :--- |
| 2014-01-15 / 2000-01-04 | 13 | `turnover`、`ref_close`、`volume_hand`、`source` |
| 2026-10-26 | 16 | `ref_close` |
| 2026-10-29 | 17 | — |

对 2026-09-30 的 508/180 行按字面量读 `turnover` 会直接抛 `BinderException`。
任何跨分区的 ext 读取都必须 `union_by_name=true` + 缺列补 NULL，否则会在老分区上崩。

#### T6.3 `axdata:tdx` 行会越界写进 ext

2026-11-11 的 `kline_etf_daily_ext` 有 **76 只 `axdata:tdx` 行，`kline_etf_daily` 里没有对应的日K**
（其中 16 只在前一交易日有）。`axdata_daily_ext.rows_to_ext` 只过滤
`close is null / vol is null`，TDX 行两列都有，所以照样落盘。
后果是 ext 与 daily 键不重合，`ext_symbol_boundary` 判红 —— 今天 ETF 健康检查 `status=red`
的两个 issue 之一就是它（另一个是 `kline_etf_enriched` 少 27 只 LOF）。

### P2（分钟链路）

- [ ] **T7** 决定 `etf_minute_sync_enabled` 是否打开（当前 `False`，
      导致 `kline_etf_minute` canonical 停在 11-06）。打开后每日多一次
      全市场 ETF 分钟拉取（约 2000+ 只），需评估耗时。
- [ ] **T8** 若要用 TDX 补分钟历史：`stock_kline_minute_tdx` 单次约 97 个
      交易日、240 根/日、无 `09:30`/`13:00`。补入时需补齐这两根空壳以对齐
      241 根约定；且**不要用它的 open**（与 LGDB 语义不同），
      只可信 `vol`/`amount`/`high`/`low`/`close`。
- [ ] **T9** 评估 `etf_kline_tdx` 的 `count>800` 崩溃
      （`truncated kline time field`）：要么修 adapter，要么在文档里标明上限。

### P3（机制）

- [ ] **T10** 把 TDX 日K 接入为 canonical 的**第二源**：需放宽 D07 红线
      （当前只允许 LGDB 权威行进 canonical）。建议语义：`source='tdx'`、
      只补 LGDB 缺失键、不覆盖已有行、`repair_source` 记补数来源。
- [ ] **T11** 标的池解析必须取维表，**不得**用 `stock_codes_tdx`/`etf_codes_tdx`
      （两者都不含 508/180）。
- [ ] **T12** 把上述校验挂到 `daily_pipeline` Step 2.3 之后作为 2.3.1，
      失败只 WARNING 不阻断（照 `sync_ext` 的做法）。
- [ ] **T13** 11-10 当天数据必须等 15:00 收盘后再写。实测 12:08 时 TDX 返回的
      11-10 日K 只有半天量（510300 ratio=0.48、000001 ratio=0.39），
      `trade_time` 仍标 15:00，属盘中快照。

### 待观察（不立即处理）

- [ ] **T14** `_promote_live_only_rows`（`index_sync.py:718`）每天把 live 独有
      品种按 `source=gtimg_agg` 并入 canonical，与 D07 明文冲突。
      需决定：改红线（承认合成行但打标）还是改成只写 live 由读取端兜底。
- [ ] **T15** `gtimg_agg` 历史脏行（如 11-06 `511360.SH` amount=641.77 亿，
      分钟表当天 amount 全 0）需单独评估，不在本次 508/180 范围。
- [ ] **T16** `docs/known-gaps.yaml` 的 `etf-lof-sparse-2026-10-30` 与
      `etf-no-bar-2026-11-09` 已覆盖部分 LOF 稀疏；T4 补完后需复核是否可删除或收窄。

## 7. 复现命令

```bash
# 日K 覆盖（单只）
curl -s -X POST http://127.0.0.1:8666/v1/request/stock_kline_daily_tdx \
  -H 'Content-Type: application/json' \
  -d '{"params":{"code":"508001.SH"}}'

# 分钟K 覆盖（单次约 97 交易日）
curl -s -X POST http://127.0.0.1:8666/v1/request/stock_kline_minute_tdx \
  -H 'Content-Type: application/json' \
  -d '{"params":{"code":"508001.SH"}}'

# 口径对拍（09-30 基准）
cd /Users/admin/projects/axdata && .venv/bin/python - <<'PY'
import duckdb
c=duckdb.connect()
print(c.execute("""select count(*) from read_parquet(
 'data/core/table=daily/parquet/*/*.parquet')
 where (ts_code like '508%' or ts_code like '180%') and trade_date='20260930'""").fetchall())
PY
```

## 8. 变更记录

| 日期 | 内容 |
| :--- | :--- |
| 2026-11-10 | 建立本文。确认 axdata 内置 TDX 即 eltdx 继任实现，无需引入 eltdx；实测日K/分钟K 覆盖、维度、单位、open 语义差异；量化幽灵行污染；登记 T1~T16 |
