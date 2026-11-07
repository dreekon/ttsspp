# TSP 待办优先级重排（2026-11-06）

> **2026-11-07 数据架构改造待办**：见
> [`data-architecture-todo-2026-11-07.md`](data-architecture-todo-2026-11-07.md)。
> 该文件是新一轮施工清单，D01–D10 已落地（D03/D07 部分）、D16–D18（D18 部分）
> 并回写实测证据；
> D11–D15/D19/D21 仍未开工。本文 T1~T16 继续作为背景和存量问题记录。

> **2026-11-06 22:30 v0.3.31 已提交**：最新交接、新增 bug B1/B2 与本次新发现
> bug 见 [`handoff-2026-11-06-v0.3.31.md`](handoff-2026-11-06-v0.3.31.md)。
> 本文 §4 的 T1~T16 仍然有效；其中“未提交 / 4729 passed”的旧状态以新交接为准。
>
> 2026-11-06 夜的最新交接（含当晚 4 个 bug 与 known-gaps 待办）：
> [`handoff-2026-11-06-night.md`](handoff-2026-11-06-night.md)。

> 本文件是 2026-11-06 核验后的执行清单，不替代
> [`todo-inventory-2026-11-05.md`](todo-inventory-2026-11-05.md) 的来源记录；
> 两者冲突时以本文件的实测证据为准，并回写旧清单状态。

## 0. 已核验事实

| 项 | 实测 | 结论 |
| :--- | :--- | :--- |
| 后端全量测试 | `4656 passed, 8 skipped, 1 xfailed`（213.26s，N0-4/N0-6 后复跑） | 通过 |
| Schema 审计 | `tables=19 files=38283 drifted=3 errors=0` | 与交接文档一致 |
| 最近分区漂移 | `kline_daily`、`kline_etf_daily`、`kline_index_daily` | 均为历史列序/缺列，11-05 旧分区 |
| 健康快照 | `red`；股票 `5570/5827`、ETF `2164/2251`、指数 `568/599` | 覆盖率黄/黄/红 |
| 跨表边界 | 修复后：股票 ext 域外 `0`、`daily_only=50`；ETF ext `2076/2182=95.1%`、缺 106 | 域外已清零，剩余为源缺口 |
| `/api/data/status` | 重启后 `health` 非空、`stats_pending=false` | N0-1 已验证 |
| `data_integrity` | `scan_recent_integrity(lookback_days=10)` 仍返回 **0 issues** | 自动修复链路仍无感 |
| 数据字典生成器 | `gen_data_dict.py` 仍只登记 13 张表 | 缺 9 张 |
| 维表事实 | `instruments.limit_up/down` 已回填（tradable 5726 → 真实价 5576 + 哨兵 1 + null 149） | D5 已落价 |
| ETF 复权 | `adj_factor_etf` 266 行 / 193 只；`review_needed.json` 17 行 | 未闭环 |
| 财政数据 | `data/financials/` 0 个 parquet；`fund_nav` 205 行 | 与旧文档 190 行不符，按 205 为准 |
| 交易日历 | `trading_calendar` 5101 行全部 `is_open=True` | 未变 |
| 写入归一 | `normalize_frame()` 5 处调用 | 覆盖日K写入/实时合并/enriched/精确修补 |

## 1. 优先级

### P0 — 会造成错误金融结果或持续污染

- **盘后补跑 job 每次触发都 TypeError — 已修复（2026-11-06 17:40）**
  `_pipeline_with_state()` 的 `_inner()` 不收参数，而 `_pipeline_retry` 传了目标
  交易日：`2026-11-06 00:00~07:00` 八次补跑全部 `TypeError`，等于整晚没有兜底
  （日志 65380~65477 行）。已把两个 helper 提到模块级、`_inner(day_override=None)`
  同时支持 0/1 个位置参数，并加 `test_pipeline_job_accepts_optional_day_override`
  锁定两种调用形态。服务已于 17:33 重启，20:00 起的补跑按新代码执行。

1. **N0-4 股票 ext 边界 — 已完成代码修复 + 11-05 清理（2026-11-06）**
   - 11-05：`ext_only=101`，其中 98 只当前在 `instruments_etf` 且已在 ETF 日K；1 只
     `002731.SZ` 是股票；2 只 `164606.SZ/164902.SZ` 既不在维表也不在 ETF 日K。
   - 根因：`lgdb_daily_ext_backfill.load_symbol_sets()` 用历史 `kline_daily` 并集做分类，
     LOF 曾出现在股票表里，于是被永久当成股票。
   - 修复：分类改为维表优先（`instruments_etf` 优先于 `instruments`），再清理/回补 11-05。
   - 实测结果：`stock_ext 5621 → 5521`，域外品种清零；98 只 LOF 已从 LGDB
     回补到 `kline_etf_daily_ext`（`1978 → 2076`）；`164606/164902` 已移出。
   - 剩余：50 只新股/北交所（LGDB ext 为空）与 106 只基金（LGDB 不覆盖）已登记
     `known-gaps.yaml`；`002731.SZ` 仍是股票 ext-only。

2. **N0-6 / M3 自动检查对丢品种无感 — 已完成检测（2026-11-06）**
   - 现状：人为删掉品种后 `scan_recent_integrity()` 仍返回 0 issues。
   - 修复：把 coverage、symbol_boundary、schema 三类 issue 接入
     `data_integrity.scan_recent_integrity()`，并复用 `data_health` 判据。
   - 实测：`scan_recent_integrity(lookback_days=10)` 从 `0 issues` 变为 **9 issues**，
     抓到 ETF 10-27~11-05 和指数 11-04 的品种回归；新增单测覆盖 10→5 只和容差内不报。
   - 后续：为已接受的回归补白名单，避免 boot 自检反复触发修复。
   - **落地后补的四个断路点（2026-11-06 17:30~19:45 实测）**：
     ① `daily_health._read()` 的 kind 白名单没跟上 `symbol_regression` → 状态整份
     判「无法读取」，boot 修补抛 `DailyIntegrityError`；② `integrity_check.KIND_LABELS`
     对未知 kind `KeyError`；③ 少品种被当 blocking，指数 11-04 少 31 只
     （`provider_unsupported`）把 `stock/etf/index` 三族 `assert_usable` 全部锁死；
     ④ 19:00 日更 Step 0 `repair_known_data()` 把这些修不回来的源缺口送进
     `run_repair`，修不干净抛 `RuntimeError` → 整条管道终止（当晚日更没跑）。
     四处均已修并加回归测试；19:46 手动重跑日更 **succeeded**（`cf21bfbf5e`）。
     `run_repair` 仍能启动、跑完 107s，剩余 24 个问题是源缺口（与
     `known-gaps.yaml` 一致），不再阻断计算。
   - **已完成（2026-11-06 20:25）**：`known_gaps.py` 接入 `data_integrity` /
     `integrity_check` / `daily_health` / 日更 / 实时门禁；命中 accepted 不进
     修补队列、不计 repairable、不锁计算，未登记仍红。存量 524 条已用
     `scripts/ops/prune_integrity_state.py --apply` 清理（备份
     `daily_integrity_state.json.bak-20261106202200`），状态归零，三族可计算。

3. **N0-5 ETF ext / daily 覆盖 — 部分完成（2026-11-06）**
   - 11-05：ETF ext 缺 204 只，全部在 `instruments_etf`；股票 ext 里另有 98 只待迁回。
   - 修复：先按 LGDB 回补，不能补的按停牌/退市/源缺口写 `known-gaps.yaml`。
   - 实测：11-05 ETF ext `1978 → 2076`，仍缺 106 只（508 REIT/180 封基/158 新 ETF）；
     LGDB 在 11-04/11-03/10-30 同样为空，属源端不覆盖。99% 验收需另接扩展字段源，
     当前只能做到“缺口有解释”。

### P0 追加 — 2026-11-06 夜（已完成）

- **30 天自检重新持久化历史 `symbol_regression` — 已修**：`record_scan` 只持久化
  5 天自动修复窗口内的少品种；窗口外从状态清理、仅留在报告；`assert_usable`
  跳过过期条目，`_repairable` 不把过期条目送进修补队列。真实 30 天自检后状态 0 条、
  三族放行。
- **停牌误报 — 已修**：少品种容差改为 `max(3, 前一日 × 1%)`。5570 只股票里
  4 只停牌不再阻断；11-04 的 87/2176≈4% 仍能抓到。
- **测试污染真实 job_store — 已修**：`test_backoff_blocks_then_expires` 改用
  tmp JobStore；历史 26 个 `test cleanup` job 已移到 `/tmp`。
- **报告状态 — 已修**：新增 `report_only` / `report_only_count` /
  `status="observed"`，过期观测显示「仅报告」而不是「待处理」。
- **升级冲突面清单 — 已完成**：`docs/upgrade-manifest.yaml`（24 个官方文件补丁 +
  8 个新增后端模块 + 10 个 ops 脚本）、`docs/upgrade-playbook.md`、
  `scripts/ops/upgrade_surface.py`；当前校验 `failures=0`。
- **容差口径统一 — 已完成（23:30）**：少品种 `max(3, 前一日 × 1%)` 已覆盖
  写前守卫、离线审计、`etf_coverage`、ETF 覆盖审计，不再只有自检一处生效。
- **30 天自检 `unconfirmed` — 已完成（23:30）**：fuyao 日历不可用时读本地
  `data/trading_calendar/all.parquet`；10-07 等节假日不再列为待核实，
  30 天报告 `uncertain_count=0`。
- **升级审计排除 `custom/` — 已完成（23:30）**：`upgrade_surface.py` 不再把
  `backend/app/custom/**` / `frontend/src/custom/**` 当官方核心。
- **历史 ETF 10-26 回补 — 已完成（23:45）**：分钟K重聚合 80 只，
  2094 → 2174 行，缺口 96 → 16；备份
  `part.parquet.bak-202611062345`。10-08/10-19/10-21/10-27/10-29 仍为源缺口，
  仅报告；10-27 因 10-26 补齐后暴露 105 只缺口（508/180/LOF），需后续决定
  回补或登记。

### P1 — 影响口径/覆盖，但不立即污染新数据

4. **指数分母与源能力 — 已完成（2026-11-06）**：`is_tradable/source_coverage`
   已落库，指数分母 `599 → 568`，健康快照 `568/568 green`；31 只缺口拆成
   30 只 `no_recent_data` + 1 只 `provider_unsupported`。
5. **N0-3 维表 status 落库 — 已完成（2026-11-06）**：股票 5726、ETF 2251、
   指数 568 已写盘；`sync_instruments` / `sync_index_instruments` /
   `sync_etf_instruments` 已接入派生，次日同步不会再冲掉。备份见
   `data/instruments*/…bak-202611061553*`。
6. **D5 维表涨跌停缺口 — 已完成落库（2026-11-06）**
   - 端口真相：eltdx 网关是 **8775**（`scripts/ops/eltdx_gateway.sh` 写死
     `--port 8775`，单元 `com.tickflow.tsp.eltdx`）；**8765 是 Hermes sidecar**，
     不是 eltdx —— 之前「8765 无响应」是查错了进程。
   - 已 `launchctl kickstart -k` 重启网关，`/health` ok，`/price-limits` 正常返回。
   - 全量回填：`backfill_price_limits.py --gateway http://127.0.0.1:8775
     --date 2026-11-06 --apply`，请求 5726 只 → 解析 5577 只（97.4%），失败批次 0；
     备份 `data/instruments/instruments.parquet.bak-20261106161618`。
   - 补充 `001381.SZ`（C皇冠，2026-11-03 上市）：新增 `--symbols` 定向参数，
     `no_price_limit` 写成哨兵 `10000.0`（与 `indicators/pipeline.py` 同约定），
     备份 `…bak-20261106161811`。
   - 最终：`instruments` 5890 行 / tradable 5726 / 真实价 5576 / 哨兵 1 /
     null 149，全部 `as_of=2026-11-06`。149 只 null 全为 `missing_pre_close`
     （601299 中国北车、600068 葛洲坝、600837 海通证券等长期无行情的老退市/合并标的），
     不是网关漏数。
   - 口径抽检：`600000.SH` 9.87 → 10.86/+10.03%（含分位取整）、
     `688981.SH`/`300750.SZ` 20%、`001381.SZ` 哨兵，均与交易所口径一致。
   - 护栏：网关 `parse_requested_codes()` 限定单次 ≤200 只，省略 `codes` 直接 400
     （实测 4ms）。此前省略 `codes` 会退化成「全 A 股一次拉」，把网关共享锁占住数分钟，
     期间 `/limit-board`、`/market-mood` 全部排队。
   - 未验证部分：11-06 股票日K尚未落盘，故今日 enriched 未生成；`as_of == 行情日`
     才采用权威价的取数口径由 `test_daily_limit_prices_require_matching_instrument_date`
     锁定（跨日不继承）。
7. **D8 / N1-2 ETF 复权因子 — 复核闭环（2026-11-06）**：17 行经整数倍
   （3x/4x/5x）判定为份额折算，已自动归类并清空 `review_needed.json`；
   覆盖率仍受 2026-07-01 前无 ext 限制，未做全历史反推。
8. **D10 `ref_close` — 已完成（2026-11-06）**：`kline_daily_ext` /
   `kline_etf_daily_ext` 契约新增 `ref_close`，回补写入；11-05 实测
   `|close/ref_close-1-pct_chg|` 最大 `2.5e-14 pp`。
9. **N1-1 历史 schema 迁移 — 已判定「自愈，不迁移」（2026-11-06）**
   - 写路径已归一：`repository._write_daily_partition()` 对所有 registry 表先
     `normalize_frame()`（`tickflow/repository.py:2771`），另 4 处写入口同样归一。
   - 实证：`kline_etf_daily/date=2026-11-06` 列序已符合契约
     （`symbol,date,open,high,low,close,volume,amount,source`），
     11-05 及更早仍是旧序（`close,open,…,date`）。
   - 结论：**新分区自愈，历史漂移是存量**；读侧按名取列不受影响，
     不做批量重写（红线：历史 Parquet 重写需备份 + dry-run）。
10. **N1-3 健康检查 H1/H2/H3/H4 — 已完成（2026-11-06）**
    - `system_health_check.py` 新增 H1~H4 四项，事实全部由一次子进程探针复用
      `schema_audit.audit_tables()` 与 `data_health.health_snapshot()`，没有第二套扫描。
    - H1 registry 缺表 → 红；H2 最近 5 分区缺必需列 → 红（列序漂移仅告警）；
      H3 最新分区比上一分区少列 → 红；H4 跨表 symbol：daily↔enriched 与
      「日K出现维表外品种」→ 红，daily↔ext 的源缺口 → 告警（已在 known-gaps 登记）。
    - 实测：`28/29 通过`（唯一失败是历史遗留的 F2 日志错误计数），
      `--self-test` **34/34** 全部坏输入被检出。

### P2 — 观测与文档

> `etf-lof-sparse-2026-10-30` 的比例容差已让 10-30 / 11-02~11-05 的正常稀疏
> 不再触发；该白名单目前只对「>1% 且全部落在 160~169/501」的缺口生效。
> 建议再观察一周后收窄前缀或删除，避免真实写入事故被静默接受。

11. `M8` 能力矩阵三态（capable/scheduled/landed）。
12. **`M11` eltdx raw summary 落盘 — 已完成（2026-11-06）**
    - 网关 `/limit-board`、`/market-mood` 每次取数把上游 `N002~N014` 原样追加到
      `data/eltdx_raw/<kind>/<date>.jsonl`，带 `fetched_at(+08:00)`、行数与派生行。
    - 同日多次调用**追加不覆盖**（11-05 两次 `N010` 实测 34 → 17，只留最后一次
      就无法复盘）；写失败只告警，不阻断取数；目录可用 `TSP_ELTDX_RAW_DIR` 覆盖。
    - 已重启网关并实测：`/market-mood?date=20261106` 落两行快照
      （limit_board 64 行明细 + market_mood 派生行，`N004=74` 原样保留）。
    - 附带修正 `--port` 默认值 8765 → 8775（8765 是 Hermes sidecar）。
13. `M13` LGDB 空 body 退避重试 + 日期 key 按表适配。
14. **`M4/N1-4` 数据字典生成器 — 已完成（2026-11-06）**
    - `docs/scripts/gen_data_dict.py` 改为自动发现磁盘表，支持
      `date=*/part.parquet`、`part.parquet|all.parquet|<名>.parquet`、
      `timeseries/date=*/part.parquet` 三种布局，输出分区数与起止范围。
    - 覆盖 **26 张**表（原 13 张），`--check` 校验「表数/标签/字段说明」完整，
      `--write` 原地替换 `docs/data-dictionary.md` §四。
    - 已 `--write`：§四 26 个表头，`--check` 返回 `✅ 覆盖完整`。
15. `N2` `full_minute=lgdb` 当日恒空、financials 空、交易日历 `is_open`、AxData sidecar。
    - 2026-11-06 新增 [`data-consumption-map.md`](data-consumption-map.md)：接入新维度前先查消费方。
    - `financials` 不是没能力（`available=true`），是手动同步从没跑过；
      AxData 的财务三表有现成消费方（财务页 + 回测基本面），公告/研报当前零消费方。
    - 2026-11-06 17:28 起财务全量同步改由 launchd 一次性 job 跑
      （每表独立子进程 + 1h 超时），不再受主服务重启影响；进度看
      `/tmp/fin_sync_out.log` 与 `/tmp/fin_sync_err.log` 的 `=== done <table> ===`。
    - **首次成功落盘（2026-11-06 17:59）**：`income` 44,616 行 / 5,577 只 / 8 期，
      实际耗时 1824s（约 30 分钟，含 0.12s 节流与约 5% 退市标的 1002 错误）。
      `/status` → `landed=true, reason=null`；`/api/financials/income?symbol=600519.SH`
      返回 2026Q3（营收 1309.7 亿 / 净利 667.2 亿）。此前「从来没成功过」的
      直接原因是同步跑在主进程里、每次都被重启打断，以及 income 跑到 17:25 后
      30 分钟无日志（上游请求无超时）；现在两者都不成立。
    - `full_minute=lgdb` 实测证据（2026-11-06）：09:30~14:59 每分钟一轮，
      全是 `1 请求 / 15~19ms / 返回空`（`minute_refresh.py` 的「全天修复」）；
      15:00 后该 job 直接停跑，**即便 LGDB 盘后有数据也不会再取**。
      结论：这条路由在盘中等于空转，修法是换源（gtimg/tdx 声明 `full_minute`）
      或改成收盘后跑一次；涉及交易时段行为，需拍板后再改。

### P3 — 调度/运维/待拍板

16. `O2` 非交易时段守卫、`O3` 新闻 job 合并、`O4-O9` 旧路径与过期断言。
17. `C1-C5` 镜像 job/周末复盘/数据日报去留。
18. `E1/E3/E4/E5/E6/E7` 实时行情准入、分钟源、种子策略、配置外置、上游 PR。
19. `X1-X4` eltdx 回补深度、财务三表、资金流替换。
20. `C7/C8` 异常波动计数、`scope=sector` 板块 JOIN。

## 2. 执行顺序

1. 修 N0-4 分类写路径（代码 + 单测），dry-run 11-05 清理方案。
2. 收盘后：备份 → 清理股票 ext 域外品种 → 用修复后的分类回补 ETF ext → 复核差集。
3. 做 N0-6，确保下次丢品种能被自动报出。
4. 做 N0-5 剩余缺口分类。
5. 今晚 15:35 管道后复核 11-06 schema 是否自愈；据结果决定 N1-1。
6. 再按 P1/P2/P3 顺序推进。

## 3. 明确不做

- 不批量重写历史 Parquet（无备份/dry-run 不执行）。
- 不用 `pct_chg` 反推 ETF 复权因子。
- 不把 LOF 的股票 ext 行原样搬到 ETF ext（`pre_close` 语义不同，必须走 ETF 取数链路）。
- 不因为 `known-gaps.yaml` 有登记就自动把新事故降级为绿色。

## 4. 2026-11-06 23:50 复查后的现存待办

> 已完成项不再列入：known-gaps 接入、少品种容差统一、节假日 `unconfirmed`、
> 10-26 ETF 回补、升级冲突面清单。以下是**当前仍存在**的事项。
>
> **v0.3.31 升级评估（2026-11-06）**：官方版本不解决下表 T1~T16 的数据
> 完整性/覆盖根因；它主要带来个股图表、ETF 分时链路、自选按需补齐和扩展
> 展示能力。逐项依据见
> [`upgrade-v0.3.31-impact-2026-11-06.md`](upgrade-v0.3.31-impact-2026-11-06.md)。

| ID | 优先级 | 待办 | 现状 / 证据 | 下一步 |
| --- | --- | --- | --- | --- |
| T1 | P1 | `full_minute=lgdb` 盘中空转 | 09:30~14:59 每分钟 1 请求 / 15ms / 空；15:00 后 job 停跑 | 拍板：换 gtimg/tdx 声明 `full_minute`，或改收盘后跑一次 |
| T2 | P1 | 历史 ETF 少品种缺口 | 30 天报告仍有 10-08(91)、10-19(22)、10-21(24)、10-27(105)、10-29(22)，均仅报告；10-27 是 10-26 回补后暴露的真实缺口 | 继续找源回补；补不回的按日期+码段登记 `known-gaps`，禁止用前一日价格冒充 |
| T3 | P1 | N0-5 ext 源缺口 | ETF ext 缺 106、股票 ext 缺 50；`known-gaps.yaml` 状态 `open` | 等 LGDB 扩类目或接其他扩展字段源；补不回前保持 `open`，不降级 |
| T4 | P1 | `etf-lof-sparse-2026-10-30` 白名单偏宽 | 160~169/501 码段全部接受；真实 16xxxx 写入事故可能被静默接受 | 观察一周后收窄前缀或删除；比例容差已能兜住正常稀疏 |
| T5 | P1 | `quote_ts` merge-upsert 保留旧值 | 收盘后无害；旧 `quote_ts` 可能让 15:00 前 batch 覆盖仍被判盘中快照 | 评估是否在权威 batch 覆盖时清空 `quote_ts`，加回归测试后再改 |
| T6 | P2 | ETF `adj_factor` 日志噪声 | 每天 `1819/2269 标的未获取复权因子`；TickFlow 无 ETF 除权权限，fuyao 不返回 ETF；事件表 267 行 / 194 只，`etf_adj_factor_derive` 可从 ext 反推 2026 事件 | 把无权限回退降为 info / 一次性提示，避免误判为数据事故 |
| T7 | P2 | `ext_market_mood` 每轮 WARNING | 表无 `symbol` 列，因子注入按异常捕获后跳过 | 显式识别“无 symbol 的 snapshot 表”并跳过，不再打 WARNING |
| T8 | P2 | `trading_calendar.load()` 缓存不区分 `data_dir` | 生产单数据目录无影响；测试/备份目录可能拿错日历 | 给缓存加 resolved path key，或明确只在单 data_dir 使用 |
| T9 | P2 | AxData sidecar | 财务主表已被 fuyao 救活，股本/股东/分红与 103 期长历史价值缩小 | 暂缓；出现真实消费方再接 |
| T10 | P2 | M11 同日 summary 不一致告警 | `data/eltdx_raw/<kind>/<date>.jsonl` 已同日追加，尚未比对告警 | 增加同日多次 summary 的差异检测 |
| T11 | P2 | `920085.BJ` 在 `kline_daily` 但不在维表 | `outside_dimension` 1 只 | 补维表或确认后登记 known-gap |
| T12 | P3 | `O2/O3/O4-O9` | 非交易时段守卫、新闻 job 合并、旧路径/过期断言 | 按旧清单逐项排期 |
| T13 | P3 | `C1-C5` | 镜像 job、周末复盘、数据日报去留 | 按旧清单逐项排期 |
| T14 | P3 | `E1/E3-E7` | 实时行情准入、分钟源、种子策略、配置外置、上游 PR | 按旧清单逐项排期 |
| T15 | P3 | `X1-X4` | eltdx 回补深度、财务三表、资金流替换 | 按旧清单逐项排期 |
| T16 | P3 | `C7/C8` | 异常波动计数、`scope=sector` 板块 JOIN | 按旧清单逐项排期 |

当前基线（2026-11-06 22:30）：

- 升级提交 `e0d59133`，baseline 提交 `649ae519`，工作区干净；
- 后端全量 `4758 passed, 8 skipped, 1 xfailed`；
- 30 天自检 `status=observed / uncertain_count=0 / report_only_count=5 /
  accepted_count=1 / blocking_assets=[]`；
- `upgrade_surface.py`：`modified_core=0 / declared_core=25 / failures=0`；
  另有 26 条 WARN（25 条 baseline 已吸收 + 1 条 HEAD 与 baseline 提交不同）。
