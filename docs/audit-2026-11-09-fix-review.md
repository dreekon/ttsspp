# audit-2026-11-09 修复交付说明（2026-11-10）

## 提交范围（main 分支，HEAD=e69ea670）

| commit | 内容 |
| :--- | :--- |
| `9fa6b0d0` | fix(audit-2026-11-09)：分区命名兼容 / 分钟 source / 数据源文档 / .env 权限（24 改 + 2 新增） |
| `7e84aac8` | docs(known-gaps)：复核 stock-ext-new-listings 归因 |
| `e69ea670` | docs(known-gaps)：登记北交所分钟线缺口 |

审查入口：`git show 9fa6b0d0 --stat` / `git diff 24cf910d..9fa6b0d0`

## 逐条对应

### P1-1 日K分区命名不兼容（= 审核 P1-1）
- 不改上游写入命名（`kline_sync._persist_daily_chunks` 首写仍落 `part-stream-{i}.parquet`）。
- 读取侧统一入口（`backend/app/tickflow/repository.py`）：`partition_parquets(dir)` / `partition_has_data(dir)` / `partition_day_files(base, day)` / `partition_signature(dir)`，`_partition_dates` 改用之。
- 调用点：repository 内 8 处、mining_preflight、backtest/factor、factors/ext_factors、custom/assistant/tools、api/ext_data（5 处 exists + 7 处 scan）、plugins/axdata/provider（新增 `_local_daily_files`）、scripts/ops/premarket_facts、scripts/daily_data_report、scripts/trading/scripts/system_health_check。
- 回归：`backend/tests/test_partition_stream_naming.py`（9 例），其中 2 例直接调用生产函数 `_persist_daily_chunks`，断言「只有 part-stream-0.parquet 时该日仍可见」。
- 注意：审核建议的「先归一今日分区」未做——2026-11-10 实测全仓 `part-stream-*.parquet` 已为 0，无需归一。

### P2-3 分钟 source 恒 null（= 审核 P2-3 前半）
- 根因：`minute_normalizer.CANONICAL_MINUTE_COLS` 不含 `source`，`_normalize_minute` 的 `keep` 把它裁掉。
- 修：`CANONICAL_MINUTE_COLS` 补 `"source"`；`_normalize_minute` 在 keep 之前落实体列（缺列 `pl.lit(source)`，有列 `fill_null`）；`custom/provider.py` 的 `_MINUTE_COLUMN_ORDER` / `_MINUTE_SCHEMA` 同步，`source` 以显式可选参数传入（classmethod 不可读 `cls.name`）。
- **存量分区不回填**，`data/kline_minute/date=2026-11-09` 仍 100% null，从下一次同步起才有值。
- 北交所缺失另立缺口 `bj-minute-missing-2026-11-10`（见下）。

### P1-2 数据源文档滞后
- `AGENTS.md` 数据源表重写：六项路由全 axdata，删 3 行过时重复行，新增「一键核对」。
- `scripts/ops/probe_data_routing.py --check` 与 `docs/agent-facts.yaml` 的 `data_source.routing.probe_values` 逐字比对（实测 exit=0）。
- `system_health_check.py` 的 G1 改为优先解析 probe value，不再解析 note 文本；G1 由 FAIL 转通过。

### P2-2 .env 权限
- `.env`、`.env.bak-20261013-225208` 已 `chmod 600`（操作系统状态，不在提交内）。

### P2-5 ext 少 47 只北交所
- 复核结论：date=2026-11-09 的 enriched 5573 / ext 5522，差 51 只 = 47 只 .BJ + 4 只深市新股，49 只上市日 ≥ 2026-05；ext 最新覆盖上市日停在 2026-09-30。**是 LGDB 不覆盖新股，不是后缀判定回退。** 已补进 `docs/known-gaps.yaml` 的 `stock-ext-new-listings-2026-11-05`。

### P2-3 后半 北交所分钟
- 新登记 `bj-minute-missing-2026-11-10`（open）：11-09 分区 1,259,126 行 / 5203 只，.BJ 0 行，同日日K 有 355 只 BJ。axdata 分钟源不返回 BJ。

## 未处理（及原因）

| 审核项 | 状态 | 原因 |
| :--- | :--- | :--- |
| P1-3 追认 axdata 插件提交 | 未做 | 属 git 历史整理，需决定改写方式；建议本次审核后单独处理 |
| P2-1 axdata 仓定版 | 未做 | 跨仓库操作，axdata 现仅剩 `?? uv.lock` |
| P2-4 交易流水停在 10-30 | 未做 | 需确认是真无成交还是导入未跑，属业务判断 |
| 存量分钟 source 回填 | 未做 | 重写历史分区有风险，且旧值不可追溯 |

## 验证

- 后端全量：`cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q` → 5186 passed / 8 skipped / 1 xfailed / 0 failed。
- 独立 worktree 复跑：5185 passed + 1 例负载敏感超时（`test_weekly_loop_waits_for_plan_day_no_catchup_on_off_day`，单跑 30 passed）。
- 服务：重启后 `/health` → `{"status":"ok","version":"0.3.34"}`。
- `system_health_check.py --quick`：24/29 通过，5 项失败均为历史遗留（C5/C6/E3/F2/H2）。
- `memory_audit.py`：FAIL 3/40，均为历史遗留。
