# 页面普遍等待的性能优化方案（2026-11-10 实测）

> 背景：用户反馈 `http://10.10.10.3:8888/` 很多页面一起变慢，DevTools 里单个 Status 请求 `等待服务器响应 26.90s`。
> 本文所有数字均为 2026-11-10 10:05–10:40 在本机（nuc10 / i7-10710U / 48GB）对 127.0.0.1:8888 实测，非估算。
> 与 `253:1080`（OpenClash SOCKS5）无关，见第 0 节。

## 0. 先排除的两个误判

| 假设 | 实测 | 结论 |
| :--- | :--- | :--- |
| 走了 10.10.10.253:1080 代理 | `scutil --proxy` 无代理；backend 环境无 `http_proxy`；`253` 只是 SSH 隧道进来的**浏览器客户端 IP**；253:1080 仅 `scripts/trading/scripts/proxy_utils.py` 对同花顺抓取用，backend 不 import | 无关 |
| 本机到后端网络慢 | 同机 `curl`：`/health` 5–50ms，`/api/alerts?limit=200` 6ms，`/api/strategies` 18ms | 无关 |

## 1. 实测数据（问题定位）

### 1.1 哪些端点真的慢

| 端点 | 实测耗时 | 数据量 |
| :--- | :--- | :--- |
| `/api/watchlist/enriched` | 1.2 / 1.4 / 1.5 / 1.6 / 2.6 / 2.7 s，峰值 **54.5 s** | 响应仅 **7.7 KB** |
| `/api/s10/premium` | 3.3 / 5.3 / 9.4 / 13.1 / 41.3 s | 响应仅 **4.0 KB** |
| `/api/settings/preferences` | 28–520 ms | 小 |
| `/api/alerts?days=7&limit=1` | 5–370 ms（波动） | 548 B |
| 其余页面端点 | 4–20 ms | — |

关键事实：**6 KB 的响应花 1.5–54 秒**，所以慢的不是传输，是服务端算力被同一件事反复吃掉。

### 1.2 真正的元凶：enriched 全量重算

`backend/app/tickflow/repository.py:781 _refresh_enriched_impl` 每次调用都要：

1. `scan_enriched_parquet(...).filter(date >= latest-300d)` → `guarded_collect`（实测 **1.7 s**，扫 17,701,811 行）
2. `compute_enriched_history_window`（`backend/app/indicators/pipeline.py:1445`）→ 实测 **17–73 s**
3. `_build_live_agg`（`repository.py:1052`）→ 7–8 s

今日 `enriched refresh done (xx.xs)` 共 **52 次**：中位 **23.5 s**、p90 **48.6 s**、最大 **92.5 s**、累计 **1530 s**；
开盘窗口 09:00–11:30 内 44 次、累计 1427 s ≈ **一个核被它占满 16% 的墙钟时间**。多个请求同时进来时。

### 1.3 为什么会反复重算（根因链，四层）

```
ext 数据写入 (intraday_persist 每分钟 / news_count ingest / 手动导入)
        │  backend/app/api/ext_data.py:1787  _refresh_views() 末尾无条件 repo.clear_cache()
        ▼
repo.clear_cache()  (backend/app/tickflow/repository.py:710)
        │  把 _enriched_cache / _enriched_history_cache / _live_agg_cache / _instruments_cache…全部置 None
        ▼
任一读接口调用 repo.get_enriched_latest()  (repository.py:1536)
        │  发现 _enriched_cache is None → 在【请求线程】同步跑 _refresh_enriched() —— 无 in-flight 去重
        ▼
每个并发请求各跑一遍 20–70 s 的全量重算，互相抢 GIL/CPU/内存带宽
```

补充放大器：

- `backend/app/services/quote_service.py:2253` 每轮实时 flush（`DEFAULT_INTERVAL = 6.0`，`quote_service.py:284`）都调用 `_flush_live_enriched`；当 `live_agg` 为空时落到"全量回退路径"，在**实时线程**里再算一遍 90 天全量：实测每 1–2 s 出现一对 `enriched 全量: 2095 只 … 耗时 4396 ms` + `enriched 全量: 9 只 … 耗时 3116 ms`，今日日志 **6250 次**。
- `backend/app/api/pipeline.py:90` 任务结束调 `repo.refresh_cache()`（`repository.py:608`，`background=False` 时**同步** `_refresh_enriched`）。
- `backend/app/main.py:117` 把 anyio 同步线程池放大到 `api_sync_thread_pool = 100`（`backend/app/config.py:229`），并发重算更容易叠在一起。
- `backend/app/api/s10_premium.py:285` 每次请求都新建 `httpx.Client` 串行跑 LGDB `keys`+`get`，`backend/app/services/lgdb_fetch.py` 默认 `timeout=10.0, attempts=3` + 空 body 退避，最坏单请求 30 s+；且 ETF enriched 缓存每轮都被 `clear_cache` 打掉，`repository.py:1328 _refresh_etf_enriched` 要重算 300 天 `compute_indicators + compute_signals`（实测 collect 0.57 s + indicators 0.93 s + **signals 9.2 s**）。

### 1.4 附带发现的两个真实缺陷

- `backend/app/factors/ext_factors.py:312-344`：`ext_market_mood` 是 market_level 表（列只有 `date/up/down/...`，无 `symbol`），但代码只区分 `timeseries` / 快照两种模式，对它走 `join(on="symbol")` → 每次都抛 `扩展表 ext_market_mood 列注入失败, 跳过该表: unable to find column "symbol"`，**每次调用打一条 WARNING 并做一次整表读取的失败尝试**（单跑 ETF 计算就复现一次）。
- `backend/app/api/ext_data.py:1741-1743` 每次 `_refresh_views` 都 `CREATE OR REPLACE VIEW instruments_ext/kline_ext`，而 `repository.py:288 _register_views` 启动时已按同样 glob 注册过 → 重复 DDL 且每次都抢 `_ddl_lock`。

## 2. 优化方案（按优先级，逐项可独立上线）

原则：**请求线程永不重算**；重算只在后台单飞；写事件只置脏位。

### P0-1 读路径去同步重算（最高收益，改动最小）

现状问题：`repository.py:1536 get_enriched_latest` 在 5 处 `self._refresh_enriched()` 直接同步跑。

改法：

1. 新增 `_enriched_dirty: bool` 与 `_rebuild_inflight` 状态；`clear_cache()` 不再置空帧，只置 `_enriched_dirty = True`。
2. `get_enriched_latest`（`repository.py:1536`，5 处同步 `_refresh_enriched()`）、`get_enriched_range`（`repository.py:1858`）、`get_live_agg`（`repository.py:1925`）、`get_enriched_latest_asset`（`repository.py:1604`，ETF/指数）里所有同步重算改为 `self._request_enriched_rebuild(asset)`：
   - 已在后台重建 → 直接返回**当前旧帧**（stale-while-revalidate）；
   - 未在重建 → 起后台单飞线程，立即返回旧帧。
3. 只有"进程刚启动、`_enriched_cache is None`"允许一次同步加载（现状的 warmup 已覆盖，其实可以直接返回空表让前端重试）。
4. 重建完成后按 `max(完成时刻, 最近一次脏位时刻)` 做 **debounce 5 s**，避免大量写事件把重建排成背靠背。

预期：`/api/watchlist/enriched` 从 1.5–54 s → **≤ 50 ms**（只做 `filter` + 2 列向量化）；`/api/s10/premium` 的 ETF 部分不再触发 9 s 重算。
覆盖测试：现有 `backend/tests/` 中 enriched 懒加载相关用例需按"返回旧帧 + 后台重建"改写断言。

### P0-2 重算本身提速 4 倍（730 天窗口快速路径）

现状问题：每次重算都扫全部 6505 个分区、17.7M 行。

实测对比（同一份数据）：

| 方案 | collect | compute_enriched_history_window |
| :--- | :--- | :--- |
| 全量（现状） | 1.69 s / 17.7M 行 | **73.18 s** |
| 仅取近 730 天 | 1.18–1.40 s / 2.79M 行 | **17.24 s** |

等价性论证：EMA12/26 半衰期约 9/18 根，2 年 ≈ 486 根交易日，递推残差 < 1e-40；MA60/区间极值/动量窗口都 ≤ 90 交易日。回测需要更长历史时走 `_enriched_history_cache` 之外的按需扫描，不影响 `filter_history`。

改法：`repository.py:844` 的 `start_full = latest - timedelta(days=300)` 改为 730 天并保留原全量路径作为兜底开关（`TSP_ENRICHED_FAST_WINDOW=1`），首次重建或数据跨年边界时允许一次全量。

预期：单次重算 30 s → **7–8 s**；配合 P0-1 后用户侧无感。

### P0-3 live_agg 独立廉价重建

现状：`live_agg` 挂在 enriched 重建尾部（`repository.py:954` 的 `_build_live_agg`），enriched 一清它必清，进而 `quote_service` 落进"全量回退"分支。

实测：EMA 递推状态用"近 2 年 + `ewm_mean(adjust=False).over('symbol')` + `group_by('symbol').agg(last)`"只需 **0.44 s**（不截断窗口要 7.1–8.0 s），加上 `_last_available_rows` 取昨日关键列即可重建 live_agg。

改法：`_build_live_agg` 增加独立入口 `rebuild_live_agg_fast(latest)`，不依赖 `_enriched_history_cache`；`quote_service._flush_live_enriched` 在 `live_agg` 为空时先调它（0.4 s），而不是落进 90 天全量回退（4.4 s）。
预期：盘中每轮实时 flush 从 3–4.7 s 降到 < 0.5 s；日志里今日 6250 次 `enriched 全量` 应归零。

### P1-1 ext 写入不再全量失效

现状：`backend/app/api/ext_data.py` 9 处 `repo.clear_cache()`（`:150` `:549` `:573` `:587` `:1101` `:1134` `:1295` `:1346` `:1364`）→ 任何 ext 写都把股票/ETF/指数/自选全部缓存打穿。

改法：
1. `_refresh_views` 结束改为 `repo.mark_ext_dirty(config_ids)`，只置脏位（配 P0-1 的 debounce）。
2. 只有"新增/删除 ext 配置、改字段增减"才需要重建宽表；纯数值更新只需下一次重建即可，且可只重建 stock 一个资产族。
3. 删除 `ext_data.py:1741-1743` 的重复视图注册，复用 `repository.py:288` 已注册的视图。

预期：盘中每分钟的 `intraday_persist` 不再触发任何重算。

### P1-2 s10/premium：加进程内结果缓存 + 超时收紧

现状：每次请求串行访问 LGDB（`_lgdb_rows_for_pool` 循环 10+ 只，每只 `keys`+`get`），`lgdb_fetch` 默认 3 次尝试 × 10 s 超时。

改法：
1. 结果缓存 TTL 20 s（盘中）/300 s（盘后），key 含 pool 配置签名；并发请求共享同一个 in-flight future。
2. 端到端预算：整批 LGDB 调用给 3 s 总预算（`httpx` 传 `timeout=3.0` + `attempts=1`），超时就用本地 `data/fund_nav/part.parquet` + ETF enriched 的 `prev_close` 兜底，把缺失列留空而不是整页 41 s。
3. `httpx.Client` 提到模块级单例（复用连接），避免每次请求三次握手。
4. 前端 `S10` 页面轮询间隔与 `staleTime` 对齐（≥ 20 s）。

预期：`/api/s10/premium` 41 s → **< 300 ms**（缓存命中）/ < 3 s（未命中）。

### P1-3 关闭"每轮实时 flush 的全量回退"

现状：`quote_service.py:2249`（`# ---- 全量回退路径 ----` 起）在**实时线程**里做 90 天扫描 + `compute_enriched`。

改法：全量回退改为"只在本进程启动后首次、且 `live_agg` 已由 P0-3 建好"时才允许；否则本轮跳过股票/ETF enriched 刷新并打 INFO（不刷屏 WARNING）。同时 `DEFAULT_INTERVAL`（`quote_service.py:284`，当前 6 s）在 fetch 返回空时退避到 15 s。

预期：消除今日日志里 **6250 次** `enriched 全量` 重算。

### P2-1 `/api/watchlist/enriched` 剩余的每请求扫描

- 端点本身的向量化部分（`watchlist.py:479-700`：以自选为主表 LEFT JOIN、涨跌停价、`pct_since_added`）对几十~几百行是亚毫秒级，实测 **4 行请求仍要 1.2–1.6 s** 说明成本在三次缓存调用上：
  - `repo.get_enriched_latest()`（`watchlist.py:507`）
  - `repo.get_enriched_latest_asset("etf")`（`:528`）→ `repository.py:1328 _refresh_etf_enriched` 每次重算 300 天 `compute_indicators + compute_signals`，实测 collect 0.57 s + indicators 0.93 s + **signals 9.2 s**
  - `_added_base_closes()`（`watchlist.py:631`）→ `repo.get_enriched_range()`（`repository.py:1858`）在 `_enriched_history_cache is None` 时**同样同步 `_refresh_enriched()`**
- 改法：三者统一走 P0-1 的"返回旧帧 + 后台重建"；ETF/指数 enriched 增加 `_warming` 守卫（当前只有股票族有）；`_added_base_closes` 的 `base_df` 及 `ext_columns` 的 JOIN 结果按 `(symbols, added_at, ext_columns, 配置签名)` 缓存。
- 前端 `frontend/src/pages/Watchlist.tsx:873` 显式给 `staleTime: 30_000`、`refetchInterval: pollingInterval(30_000, live, visible)`，不要继承全局 5 s 后每 5 s 再打一次 1.5–54 s 的请求。

### P2-2 alert 计数 O(1)（顺带，低成本）

`backend/app/services/alert_store.py:81 list_recent` 与 `:180 count` 每次都把整个 JSON 文件 `json.loads` 一遍再排序；`Layout.tsx:585` 每 15 s 打一次 `/api/alerts?limit=1`（实测 0.37 s 峰值）。
改法：读取时维护内存索引（文件签名 mtime+size 变化才重载一次并同时算出 total），`count` 读索引。

### P2-3 传输层（收益有限，但零风险）

- 后端无 GZip：`backend/app/main.py:611` 只有 `CORSMiddleware` 与两个 `@app.middleware("http")`，实测响应无 `content-encoding`。加 `GZipMiddleware(minimum_size=1024)`，`/api/strategies`（43 KB）这类接口可省 80% 流量。
- 静态资源加 immutable 缓存头 + 指纹文件名（`frontend/vite.config.ts` 已生成 hash 文件则可直接配 `cache-control`）。
- 对 SSH 隧道访问，建议直接在本机浏览器访问 `http://127.0.0.1:8888`（或走 SSH `-L` 而非 `-D` SOCKS），避免 SOCKS 转发对长连接的额外开销。

### P2-4 ext_factors 缺陷修复

`backend/app/factors/ext_factors.py:312` 按 `cfg.mode` 分支前先判 `"symbol" in schema`：不含 `symbol` 的市场级表（`ext_market_mood`）走"按 date 合并"分支或直接跳过，并只 WARNING 一次（模块级 `_warned` 集合）。消除每次调用的整表失败读取与刷屏。

## 3. 建议实施顺序与验证口径

| 阶段 | 内容 | 预期用户可见变化 | 验证方式 |
| :--- | :--- | :--- | :--- |
| 1 | P0-1 + P0-2 + P0-3 | 所有页面首屏从 1.5–54 s 降到 < 200 ms | 连续 3 分钟每 2 s 打 `/api/watchlist/enriched`、`/api/s10/premium`，看 p50/p95；日志 `enriched refresh done` 次数从 52 次/日降到 < 10 次/日 |
| 2 | P1-1 + P1-2 + P1-3 | 盘中不再出现整段卡顿 | 盘中 30 分钟内 `enriched 全量` 日志计数 = 0；`premium` p95 < 3 s |
| 3 | P2-* | 细节体验 | 单测 + `pnpm build` + `npx tsc --noEmit` |

每个阶段都要跑 `cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q`（当前基线 5195 passed / 8 skipped / 1 xfailed），并重启服务后核对 `/health` 与三族 `assert_usable`。

## 4. 风险与回滚

- P0-1 会把"刚写入数据后立刻读到旧数据"的窗口从 0 变成 ≤ 重建耗时 + debounce（约 5–10 s）。对有强一致要求的研究/回测端点，保留 `refresh=True` 显式同步路径（`pipeline.py` 与 assistant tools 已按此调用）。
- P0-2 的 730 天窗口需要回归：`backend/tests/` 中 enriched 指标快照测试要逐列对比全量 vs 快速路径的输出（建议加一个等价性测试，容差 1e-9）。
- 所有改动都必须保留现有原子写与换代校验（`EnrichedGenerationUnavailableError`）。

## 附：复现命令

```bash
T=$(python -c "import json;d=json.load(open('data/user_data/auth.json'));print([k for k,v in d['sessions'].items() if v>9e9][0])")
for ep in "/api/watchlist/enriched" "/api/s10/premium" "/api/alerts?limit=200"; do
  curl -s -H "Cookie: tf_session=$T" -o /dev/null -w "$ep %{time_total}s\n" "http://127.0.0.1:8888$ep"
done
grep -o "enriched refresh done ([0-9.]*s)" data/tsp-stderr.log | sed 's/[^0-9.]//g' | sort -n | tail -20
```
