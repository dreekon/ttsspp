# 交接：2026-11-06 夜（23:30）

> **2026-11-06 22:30 后**：v0.3.31 已提交（`e0d59133` + `649ae519`），
> 工作区已干净；本文 §0/§3 的“未提交 / 4729 passed”已过期。
> 换会话优先读 [`handoff-2026-11-06-v0.3.31.md`](handoff-2026-11-06-v0.3.31.md)。
>
> 换会话继续用。先读 §0 和 §3；细节按需展开。
>
> **2026-11-06 20:30 续会话更新**：§3-P0 的 known-gaps 接入、全量测试、工作区备份、
> 11-06 收盘核对均已完成，详见 §7；P1/P2/P3 未动。
>
> **2026-11-06 23:30 续会话更新**：少品种容差已统一到写前守卫/覆盖告警/离线审计，
> 30 天自检的节假日 `unconfirmed` 已用本地交易日历消除，升级审计已排除
> `custom/`；全量 4729 passed，详见 §7.7。

## 0. 一句话状态

- 服务 `/health` ok；今晚 19:46 手动重跑的日更 **succeeded**（job `cf21bfbf5e`）。
- 30 天自检最新报告 `status=observed / uncertain_count=0 / report_only_count=5 /
  accepted_count=1`，`blocking_assets=[]`。
- 财务 4 表全部落盘：income / balance_sheet / cash_flow 各 **44,616 行 / 5,577 只**，
  metrics 5,577；shares 0（扶摇无接口）。
- 工作区已干净：升级提交 `e0d59133` + baseline `649ae519`（2026-11-06 22:23）。
- known-gaps 已接入（§7.1）；少品种容差已统一（§7.7）；历史 ETF 10-26
  已回补 80 只（§7.7）。
- 升级后全量测试 **4758 passed, 8 skipped, 1 xfailed**；此前 4729 为升级前记录。

## 1. 今天完成的

| 项 | 结果 | 证据 |
| :--- | :--- | :--- |
| D5 涨跌停价 | 请求 5726 → 解析 5577（97.4%）；`001381.SZ` 哨兵 10000；149 只 `missing_pre_close` | 维表 `limit_up/down`，备份 `data/instruments/…bak-2026110616*` |
| N0-4 股票 ext 边界 | 股票 ext 5621→5521，域外 100→0；98 只 LOF 回补 ETF ext 1978→2076 | 11-05 分区，备份 `part.parquet.bak-20261106141339` |
| N0-6 品种回归检测 | `scan_recent_integrity` 0→9 issues；boot 只修 5 天窗口 | 今日 6 个坏分区（ETF 10-30~11-05、指数 11-04） |
| N1-3 健康检查 H1~H4 | 实跑 28/29（唯一失败是既有 F2 日志计数），`--self-test` 34/34 | `scripts/trading/scripts/system_health_check.py` |
| N1-4 数据字典 | 自动发现 13→26 张表，`--check` ✅ 覆盖完整 | `docs/scripts/gen_data_dict.py`、`docs/data-dictionary.md` §四 |
| M13 LGDB 空 body | 2s/5s/10s 退避，3 个调用点迁移 | 新 `backend/app/services/lgdb_fetch.py`，6 测试 |
| M8 财务三态 | `/status` 增 `landed/reason/schedule` | `test_financials_status.py` 5 条 |
| M11 eltdx raw summary | `data/eltdx_raw/<kind>/<date>.jsonl`，同日追加不覆盖 | 18:42 定时拉取已自动写（limit_board 3 行 / market_mood 2 行） |
| 数据消费地图 | 四态 A/B/C/D + 30 行表矩阵 + 6 张 ext + 接入 Checklist | `docs/data-consumption-map.md` |
| 财务全量 | launchd 一次性 job（每表子进程 + 1h 超时），17:28 启动、19:31 完成 | `/tmp/fin_sync_out.log`；`/status` landed=true |

## 2. 今天踩的坑（同一条链上的 4 处）

背景：`N0-6` 新加“少品种”检测（`symbol_regression`）。检测本身对，但下游四处没跟上：

1. **17:30 状态整份不可读**：`daily_health._read()` 的 kind 白名单没有新 kind
   → `DailyIntegrityError`，boot 修补 1 秒失败。
2. **17:33 报告 KeyError**：`integrity_check.KIND_LABELS[i.kind]` 对未知 kind 直接抛。
3. **17:39 全站计算被锁死**：少品种以 `needs_raw=True` 进状态后，`assert_usable`
   把它当 blocking；指数 11-04 少 31 只（provider_unsupported）→
   `stock/etf/index` 三族全 BLOCKED，回测/选股/enriched 全部拒绝计算。
4. **19:00 日更被拦在第一步**：管道 Step 0 `repair_known_data()` 把这些修不回来的
   源缺口送进 `run_repair`，修不干净就 `RuntimeError("修补后仍有 N 个问题")`，
   整条 `run_now` 终止（当晚日更没跑）。

修复（均已加回归测试）：

- `daily_health`：kind 只校验“非空字符串”；`assert_usable` 跳过
  `symbol_regression`（临时兜底，known-gaps 接入后可去掉）；
- `integrity_check`：`KIND_LABELS.get(kind, kind)`；`_repairable` 排除
  `symbol_regression`；
- `data_integrity.boot_integrity_check`：自动修补的 actionable 也排除它；
- 结果：19:46 重跑日更 **succeeded**（此前 19:00 死在 Step 0）。

教训：

- **“能检测” ≠ “能修” ≠ “不阻断”**，三段要分别验收；
- 单测都在 tmp 目录，覆盖不到真实状态文件、修补链路和下游阻断判定；
- 新 kind 不要靠白名单，判定要数据驱动（known-gaps accepted），否则每加一类就炸一次。

## 3. 未完成 / 优先级重排

### P0 — 已完成（详见 §7）

> 以下 4 项均已完成：known-gaps 接入（§7.1）、全量测试（§7.2）、工作区备份
> （§7.2）、11-06 收盘核对（§7.3）。保留原文仅作决策记录，不要再按“待做”处理。

1. **known-gaps 接进 `data_integrity`（用户已拍板）**
   - 语义：issue 命中 known-gap（表 + kind + 日期范围 + 品种范围）→ `accepted`：
     不进修补队列、不计 `repairable_count`、不锁 `assert_usable`；**未登记仍红**。
   - 匹配建议：`table` 精确、`kind` 可选、`since/until` 日期区间、
     `symbols`（精确列表）或 `symbol_prefixes`（代码前缀）；多品种 issue 用“全部命中才算 accepted”。
   - 存量：`data/user_data/daily_integrity_state.json` 现有 **524 条**待修
     （ETF 485 / 指数 31 / 股票 8，最早 10-08），需一次性按 accepted 重写或清理。
   - yaml 至少补 2 条：ETF LOF 稀疏（`kline_etf_daily`，10-30 起，
     前缀 160/161/162/163/164/165/166/501）、指数 31 只（`kline_index_daily`，
     11-04 起，精确 symbols；`index-fuyao-unsupported` 的 since 要改到 11-04）。
   - 依据：LGDB `日k:<code>:<ymd>` 严格按 code 匹配，11-03 命中 2/8、
     11-04 0/6、11-05 0/6 —— 这些 LOF 是“时有时无”，补不回来；
     指数 LGDB 命中 1/5、fuyao 固定不覆盖。
2. **全量测试复跑**：`_repairable` 改动后只跑了 107 条定向。
3. **提交或备份工作区 — 已完成**：已提交 `e0d59133` + `649ae519`，工作区干净。
4. **复核 11-06 收盘口径**：`kline_daily/date=2026-11-06` 已在 19:47 被 fuyao 批量
   重写，但 `quote_ts` 仍是 `17:12:05`（>15:00，不算盘中快照）；确认合并语义是否
   保留了盘中时间戳、close 是否官方值。

### P1 — 口径/覆盖

5. **ETF 少品种容差按比例 — 已完成（23:30）**：`max(3, 前一日品种数 × 1%)`
   已统一到自检、写前守卫、`etf_coverage` 和 ETF 覆盖审计。当前 5 天少
   13/17/16/7/15（0.3%~0.8%）全部不报；11-04 事故 87 只（≈4%）仍能抓到。
6. N0-5 剩余源缺口：ETF ext 缺 106、股票 ext 缺 50 —— 已在 `known-gaps.yaml`（open）。
7. `full_minute=lgdb` 当日恒空：09:30~14:59 每分钟 1 请求 / 15ms / 空，15:00 后 job 停跑；
   修法二选一：换源（gtimg/tdx 声明 full_minute）或改收盘后跑一次（需拍板）。
8. `trading_calendar` 5101 行全部 `is_open=True`（只有开市日）。自检已把它
   作为 fuyao 日历失败时的回退（23:30），但本地表过期时仍会退回工作日近似，
   需保持采集任务。

### P2 — 观测与扩展

9. AxData sidecar（股本/股东/分红 + 103 期长历史）：财务主表已被 fuyao 救活，价值缩小。
10. M11 增强：同日两次 summary 不一致时告警（数据已在 `data/eltdx_raw/`）。
11. `ext_market_mood` 因子注入每轮 WARNING（表无 `symbol` 列）——降噪或显式跳过。
12. `920085.BJ` 在 `kline_daily` 但不在维表（`outside_dimension` 1 只）。

### P3 — 调度/运维

13. 沿用旧清单：`O2/O3/O4-O9`、`C1-C5`、`E1/E3-E7`、`X1-X4`、`C7/C8`。

## 4. 红线 / 操作约束

- 不 `git reset` / `checkout -- .` / `clean` / `stash drop`；升级已提交，不要回退。
- 历史 Parquet 重写必须先备份 + dry-run。
- 测试必须 `env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV` + `uv run`（沙箱外）。
- 沙箱内 `curl 127.0.0.1` 会被拦；`launchctl list | grep` 为空，用
  `launchctl print gui/$(id -u)/<label>`。
- eltdx 网关在 **8775**（8765 是 Hermes sidecar，也会回 `/health`）。
- 读 `/api/*` 需 `Cookie: tf_session=<token>`，token 取
  `data/user_data/auth.json` 的 `sessions` 首键。

## 5. 复现 / 验收命令

```bash
# 今晚日更结果（应为 succeeded）
curl -s -H "Cookie: tf_session=$TOKEN" "http://127.0.0.1:8888/api/pipeline/jobs?limit=1"

# 三族不再被阻断（应全 OK）
cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet python -c "
from pathlib import Path; from app.services import daily_health
r=Path('../data').resolve()
[print(a, 'OK' if not daily_health.assert_usable(r,a) else 'BLOCKED') for a in ('stock','etf','index')]"

# 财务
curl -s -H "Cookie: tf_session=$TOKEN" http://127.0.0.1:8888/api/financials/status

# M11 快照（同日多行）
wc -l data/eltdx_raw/*/2026-11-06.jsonl

# 检测仍然有效（应仍报 6 个坏分区，known-gaps 只改判定不改检测）
cd backend && ... python -c "from app.services.data_integrity import scan_recent_integrity; ..."
```

## 6. 关键文件

- `backend/app/services/data_integrity.py`（scan / boot / 修补入口）
- `backend/app/services/daily_health.py`（状态文件 / assert_usable）
- `backend/app/services/integrity_check.py`（报告 / _repairable / run_repair）
- `backend/app/services/data_health.py`（`load_known_gaps` / 健康快照）
- `backend/app/jobs/daily_pipeline.py`（Step 0 修补 / `_pipeline_with_state`）
- `docs/known-gaps.yaml`（待补 2 条）
- `docs/todo-priority-2026-11-06.md`（旧优先级清单）
- `docs/data-consumption-map.md`（新维度接入前先查）
- `scripts/ops/eltdx_gateway.py`（M11 快照 / 8775）

## 7. 续会话完成（2026-11-06 20:30）

### 7.1 P0-1 known-gaps 接入（完成）

- 新增 `backend/app/services/known_gaps.py`：按 `table` + 可选 `kind` +
  `since/until` + `symbols`/`symbol_prefixes` 匹配；多品种 issue 必须全部命中；
  只有 `status: accepted` 参与降级。
- 接入点：`data_integrity.accepted_gap / is_accepted / pending_issues`、
  `integrity_check._repairable / _make_report / run_repair`、
  `daily_health.assert_usable / record_scan / record_issues`、
  `boot_integrity_check`、日更 Step 0 / 收盘后复扫、`api/settings.py` 实时门禁。
- 报告新增 `accepted` / `known_gap` / `accepted_count`；全部为 accepted 时
  `status="accepted"`；前端自检面板同步展示。
- `known-gaps.yaml` 新增：
  - `index-symbol-regression-2026-11-04`（31 只精确指数代码）；
  - `etf-lof-sparse-2026-10-30`（160~169 / 501 码段，实测 recent issue 含 167/168，
    因此比原计划多收 167/168/169）；
  - `index-fuyao-unsupported.since` 改为 `2026-11-04`。
- 存量清理：`scripts/ops/prune_integrity_state.py --apply`，524 条全为
  `symbol_regression`，其中 99 条 accepted、425 条超出 7 天扫描窗口；清理后
  状态 0 条。备份 `data/user_data/daily_integrity_state.json.bak-20261106202200`。
- 实测：`scan_recent_integrity()` 仍报 **6** 个坏分区（检测未削弱）；
  7 天自检报告 `status=accepted / accepted_count=6 / repairable_count=0`；
  `stock/etf/index` 三族 `assert_usable` 全部放行。

### 7.2 P0-2 / P0-3（完成）

- 全量后端：`4717 passed, 8 skipped, 1 xfailed`（257s）。
- 前端：`npx tsc --noEmit` 通过；`DataIntegrityPanel` 6 条测试通过。
- 工作区备份：`/tmp/tsp-worktree-20261106-2028.tar.gz`（81 个改动/新增文件，
  不含 data/node_modules）。

### 7.3 P0-4 11-06 收盘核对（完成）

- `kline_daily/date=2026-11-06`：5572 行，`quote_ts` 全部为
  `2026-11-06 17:12:05+08:00`（合并保留的收盘定版时间，>15:00 不判盘中快照）。
- 抽样对照 fuyao 官方日K：`000001.SZ 11.81 / 000002.SZ 3.24 /
  600519.SH 1453.0`，volume 也一致 → **close 是官方值**。
- 备注：merge-upsert 会保留旧 `quote_ts`（repository `_optimistic_upsert_partition`
  的 `source/quote_ts` coalesce）。收盘后无害；若未来在 15:00 前用 batch 权威行
  覆盖盘中分区，需另评估 `quote_ts` 是否应清空，避免被继续判为盘中快照。

### 7.4 服务验证

- `launchctl kickstart -k` 重启后 `/health` `status=ok`（version 0.3.30）。
- boot 日志：`boot integrity check: 6 个坏分区均命中已登记缺口, 不自动修复`。

### 7.5 新发现（2026-11-06 20:50，未修）

- **30 天自检会把历史 `symbol_regression` 重新写回状态并再次锁死 stock/ETF**：
  实测 `run_check(lookback_days=30)` → 24 issues / 18 repairable / 425 条状态；
  10-08~10-29 的 ETF 损失（91/8/17/…/24 只）与 10-08/10-19 的 8 只股票停牌
  被重新登记，`assert_usable(stock/etf)` 再次 BLOCKED。已用
  `prune_integrity_state.py --apply` 恢复（状态 0、重新生成 7 天 accepted 报告），
  但根因未修：`record_scan` 会把扫描窗口内所有 `symbol_regression` 持久化。
  建议：① `record_scan` 只持久化 7 天内（或 5 天自动修复窗口内）的
  `symbol_regression`；② `_repairable` 对超出窗口的该 kind 返回 False（仅报告）；
  ③ 配合 P1-5 按比例容差，减少停牌/稀疏 LOF 的误报。
- **股票停牌被当丢品种**：10-08 的 `000582.SZ/000668.SZ/002388.SZ/300773.SZ`、
  10-19 的 `301468.SZ/603517.SH/603759.SH/603838.SH` 前后交易日仍有数据，
  是停牌不是丢数；当前 `symbol_regression` 未区分，停牌 ≥4 只的一天会阻断股票计算。
- **测试污染真实 job_store**：`backend/tests/test_integrity_symbol_repair.py:266`
  在真实 `data/job_store` 留下 failed 的 `test cleanup` 任务（已观测
  `14ac66118b`、`254357f16b`），会干扰 `/api/pipeline/jobs` 与日报失败计数。
- **ETF LOF 缺口范围偏宽**：`etf-lof-sparse-2026-10-30` 接受 160~169/501 码段的
  所有少品种；若这些码段发生真实丢数（如 11-04 类写入事故），会被静默接受。
  508/180/159 仍会报警，但 16xxxx 的写入事故需要靠 P1-5 比例容差兜底。

### 7.6 新发现问题的修复（2026-11-06 22:00）

- **P0 已修**：`daily_health.record_scan` 现在只持久化自动修复窗口
  （`AUTO_REPAIR_MAX_LAG_DAYS=5`）内的 `symbol_regression`；窗口外的从状态清理，
  仅保留在报告。`assert_usable` 跳过过期条目，`_repairable` 对过期条目返回
  False。真实数据 30 天自检后状态仍为 0，`repairable=0`，三族放行。
- **停牌误报已修**：少品种容差改为 `max(3, 前一日 × 1%)`。30 天窗口里
  10-30 / 11-02~11-05 的 ETF 7~17 只缺口不再报；10-27/10-29 的 22~25 只
  （>1%）仍报但已超窗口，仅报告；11-04 的 87/2176≈4% 仍能抓到。
- **报告状态**：新增 `report_only` / `report_only_count` / `status="observed"`，
  前端显示「历史观测仅报告」，不再把 9 个过期观测显示成「待处理」。
- **测试污染已修**：`test_backoff_blocks_then_expires` 改用 tmp JobStore；
  历史 26 个 `test cleanup` job 文件移到
  `/tmp/tsp-jobstore-test-junk-20261106`。
- **测试超时**：`test_data_integrity_api.finished` 的 3 秒 deadline 改为 15 秒
  （HEAD 版本同样会超时，属既有测试稳定性问题）。
- **升级隔离**：新增 `docs/upgrade-manifest.yaml`（24 个 core_patches +
  8 个新增后端模块 + 10 个 ops 脚本）、`docs/upgrade-playbook.md`、
  `scripts/ops/upgrade_surface.py`；`upgrade_surface.py` 当前输出
  `modified_core=24 / declared_core=24 / failures=0`。
- **验证**：后端全量 `4721 passed, 8 skipped, 1 xfailed`；前端 `tsc --noEmit`
  通过、`DataIntegrityPanel` 7 条测试通过；升级清单 3 条结构测试通过。

### 7.7 容差口径统一、自检日历回退与升级审计修正（2026-11-06 23:30）

- **少品种容差上一轮只改了一半（新发现，已修）**：上一轮把
  `scan_recent_integrity` 改成 `max(3, 前一日 × 1%)`，但同一口径还有 4 个
  调用点仍是固定 3 只：
  - `daily_partition_audit.partition_regression()`（整分区写前守卫）；
  - `daily_partition_audit.is_regression()` / `format_audit()`（离线审计）；
  - `pipeline_state.etf_coverage()`（08:00 数据就绪告警）；
  - `index_sync._end_etf_coverage_audit()`（ETF 覆盖审计）。
  后果：5570 只股票里 4 只停牌，写前守卫会拒绝整分区覆盖；2176 只 ETF 里
  4 只停牌，08:00 仍会报「ETF 未就绪」。已统一为
  `symbol_loss_tolerance(prev_rows)`，并加 3 条回归测试。
- **30 天自检的 `unconfirmed`（已修）**：`scan_recent_integrity` 在 fuyao
  日历不可用时直接回退工作日近似，10-07 这类节假日会被列成「缺失待核实」。
  新增 `_scan_calendar()`：fuyao 优先，失败时读本地
  `data/trading_calendar/all.parquet`（只含开市日，覆盖 2006~2026-12-31）。
  实测 11-06 / 11-07 的 30 天 deep 扫描均为 7 个 `symbol_regression`、
  0 个 `unconfirmed`；重启后重新触发 30 天自检，报告
  `status=observed / uncertain_count=0 / report_only_count=6 /
  accepted_count=1`（10-26 回补后 report_only 降为 5）。
  注意：本地表过期时仍按原逻辑退化，需保持交易日历采集任务。
- **升级冲突面脚本误判 `custom/`（已修）**：`upgrade_surface.py` 的
  `CORE_GLOBS` 包含 `backend/app/**`、`frontend/src/**`，把
  `backend/app/custom/**` 和 `frontend/src/custom/**` 也当成官方核心；
  以后在 custom 里改文件会被误报「未登记 core_patches」。已增加
  `CUSTOM_GLOBS` 排除，并加测试锁定。
- **历史 ETF 10-26 回补（已完成）**：dry-run 显示 LGDB 可取回 0 只、当日
  分钟K可重聚合 80 只；备份
  `data/kline_etf_daily/date=2026-10-26/part.parquet.bak-202611062345`
  后写入 80 行（`source=gtimg_agg`），10-26 从 2094 → 2174 行，缺口
  96 → 16（已在 1% 容差内）。10-08/10-19/10-21/10-27/10-29 的 LGDB 与
  分钟K均取不到，保持仅报告。
  **副作用**：10-26 补齐后，10-27 相对前一日的缺口从 25 暴露为 105
  （57 只 508 REIT + 23 只 180 封基 + LOF）；这是真实缺口，仍仅报告，
  不要用 10-26 的价格冒充 10-27。
- **验证**：定向 86 passed；后端全量
  `4729 passed, 8 skipped, 1 xfailed`（251s）；`upgrade_surface.py`
  仍为 `modified_core=24 / declared_core=24 / failures=0`；
  `/health` ok，`blocking_assets=[]`。

### 7.8 现存待办已落盘（2026-11-06 23:50）

- 复查后把当前仍存在的事项按 T1~T16 记入
  [`todo-priority-2026-11-06.md`](todo-priority-2026-11-06.md) §4；
  已完成项（known-gaps 接入、容差统一、节假日 `unconfirmed`、10-26 回补、
  升级冲突面清单）不再列入待办。
- 当前没有新的代码级 P0/P1；剩余主要是 `full_minute` 拍板、历史 ETF 缺口
  回补/登记、ext 源缺口和两条日志降噪。
