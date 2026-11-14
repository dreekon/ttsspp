# AxData 接入 TSP 数据源体系 · 架构设计与任务分解

| 项 | 内容 |
| --- | --- |
| 文档 | 架构设计 + 任务分解（对应 PRD `axdata-integration-prd.md` 需求池 14 条） |
| 作者 / 日期 | 高见远（架构师） / 2026-11-08 |
| 消费方 | `/Users/admin/projects/tsp`（v0.3.33） |
| 供应方 | `/Users/admin/projects/axdata`（API 8666） |
| 验证方式 | 本设计的**每个 AxData 端点与字段均由本次会话 curl / parquet 实测**，结论以实测为准 |

---

## 0. 实测校准（先纠正三条上游假设，会影响工期与风险等级）

我启动 AxData API（`uvicorn apps.api.main:app --port 8666`）后逐项实测，有三处与交接材料不一致：

| # | 交接材料说法 | 实测结论 | 影响 |
| --- | --- | --- | --- |
| C-1 | `daily` 只有 11 列，**无 `pre_close`/`change_pct`**，provider 必须派生 | **错**。`daily` 物理布局是「2308 个 `YYYYMMDD.parquet`（10 列，1990s 老源）+ 1 个 `stockdb.part-000.parquet`（20,016,039 行 / **25 列**，含 `pre_close,ref_close,change,pct_chg,turnover,amplitude,is_st,total_share,float_share,total_mv,float_mv,pe_ttm,pb,name`）」；`/v1/query` 对 `000001.SZ` 实测返回 `pre_close=11.64, pct_chg=-0.86` | **P0 不需要任何派生**，最大技术风险项消失，T-03 工期下降约一半 |
| C-2 | `amount` 文档写千元、需实测 | **实测为「元」，零换算**。`510050.SH` 20261106：`vol=6,231,907`(手) × 100 × 2.902 = 18.05 亿 = `amount=1,805,510,000`，三只样本（沪深 ETF / LOF / 北交所）全部吻合。`/v1/tables/daily` 的 `unit:"thousand CNY"` 是**错误的元数据** | `amount` 直接透传；但要加一条断言防回归 |
| C-3 | 分时/日线均需自己拼装、BJ 后缀对齐 | 后缀**已与 TSP symbol 同构**：20261106 全市场 7596 行 = SZ 3918 / SH 3370 / **BJ 308（`920xxx.BJ`）**，零转换。但 `eastmoney_stock_realtime_snapshot` 返回 `920085.SH` / `920175.SH`（**北交所被标成 .SH**） | 映射层必须走 `symbol_codec`，禁止信任源端后缀（否则复现 2026-10-29 事故） |

另外实测发现两个「看似可用实则有毒」的接口，设计里已排除：`stock_zh_a_spot_tx` 对 `600519.SH` 返回 `last_price=6.7`（应为 1453，字段错位）；`eastmoney_stock_realtime_snapshot` 打的是 `push2delay`（**延时行情**）且 BJ 后缀错。

---

## 1. 方案总览

两条通道，物理上不可合并（AxData 红线：`/v1/query` 只读已入库数据，永不请求第三方源）。

```mermaid
graph TB
  subgraph TSP["TSP 后端 v0.3.33"]
    PREF["data/user_data/preferences.json<br/>每日生效路由"]
    CAP["capabilities.build_capability_matrix<br/>(不改)"]
    LOAD["custom/loader.py<br/>扫描 plugins/*/plugin.yaml (不改)"]
    KS["services/kline_sync.py<br/>日K / 分钟同步"]
    QS["services/quote_service.py<br/>实时轮询 60s"]
    SET["api/settings.py<br/>能力矩阵 / 切源"]
  end
  subgraph PLUG["backend/app/plugins/axdata/ (新增)"]
    PRV["provider.py<br/>Provider 实现 + 节流缓存"]
    MAP["mapping.py<br/>唯一口径出口"]
    CLI["client.py<br/>httpx + 分页 + 错误归一"]
  end
  subgraph AXD["AxData @127.0.0.1:8666"]
    HQ["GET /health"]
    QU["POST /v1/query<br/>已入库只读"]
    RQ["POST /v1/request/{iface}<br/>实时，不落库"]
  end
  PREF --> CAP --> LOAD --> PRV
  SET --> CAP
  KS -->|"daily / minute / adj_factor"| PRV
  QS -->|"realtime"| PRV
  PRV --> MAP --> CLI
  CLI --> HQ
  CLI --> QU
  CLI --> RQ
  QU --> DK[("data/core/table=daily<br/>20.0M 行(含 ext 25 列)")]
  RQ --> UP["腾讯 gtimg / 通达信 TDX"]
  KS -.->|"R-04 一键回退"| FU["fuyao 插件 (保留不动)"]
  KS -.->|"R-04 一键回退"| LGD["lgdb :3029 直连 / :3021 桥 (保留不动)"]
  QS -.->|"R-04 一键回退"| FU
```

数据流一句话：**TSP 只认 provider 契约 → provider 只认 client 返回的原始 dict → 一切换算收敛在 mapping.py → client 是唯一知道 AxData 长什么样的地方。**

---

## 2. 三个 D 问题的决策

### D-1 接入模式：**A（常驻 HTTP），并且是「一 provider 双通道」；B 降为 P1 备选；C 否决**

| 候选 | 决策 | 理由 |
| --- | --- | --- |
| A 常驻 HTTP | ✅ **P0 采用** | 唯一能同时覆盖两个数据面的形态：历史走 `/v1/query`，实时走 `/v1/request/*`。且只有 A 能让「AxData 挂了」表现为**一个可探测的失败点**（`/health`），这是 R-05/AC-5 的前置条件 |
| B 进程内直读 parquet | ❌ P0 / ⏳ P1 备选 | 读 `stockdb.part-000.parquet`（1.26GB）确实最快，但它**破坏两库物理隔离**（PRD 非目标），且 AxData 一改布局就断（本会话就发现 `table=daily/parquet` 里混着单文件分片与按日文件——布局已在演进），更关键：**实时仍拿不到**，等于被迫维护 B+A 两套 |
| C 再写一个 3021 式桥 | ❌ 否决 | 复制「端点二义性」这个正在被修的病灶，且新进程不在任一仓库内（3021 桥已是维护痛点） |

**前置阻塞：是，但可并行。** AxData 常驻确实是 P0 的硬前置（`launchd` 单元 `com.axdata.webconsole.plist` 存在但进程未起，8666 实测 502）。处理方式：
- 运维动作（**不属于工程师任务**）：`launchctl kickstart -k gui/$(id -u)/com.axdata.webconsole` 并把 `AXDATA_API_HOST=127.0.0.1` 固定（当前默认 `0.0.0.0` 对内网开放，个人自用场景没必要）。
- 工程师侧：`check` 探针把「服务活着」变成**可灰显的状态**，因此 T-02/T-03 的全部契约测试用 mock/fixture 离线可跑，**不被服务可用性阻塞**；只有 T-03 的端到端验收（AC-1）需要服务在跑。

### D-2 实时通道节流：**单轮批量 + 进程内短 TTL 缓存 + 最小轮间隔，禁用按需直取全市场**

选型依据（全部实测）：

| 接口 | 实测结果 | 结论 |
| --- | --- | --- |
| `tencent_realtime_snapshot` | 11 码混合（股票/ETF/**LOF**/指数）一次返回，`asset_type` 正确（LOF 161725/160632 判为 `etf`），`change_pct` 为**百分数**，`volume` 手、`amount` 元，**200 码 / 500 码批量均通过**（URL 4521 字符），`empty_codes` 显式回报 | ✅ **P0 唯一实时接口** |
| `etf_realtime_snapshot_tdx` | 支持 list、字段最全（含 `pre_close`），但**仅 ETF**，且 `change_pct` 给 6 位小数 | 备用（ETF 单品种补拉） |
| `etf_realtime_rank_tdx` | 可用，但语义是**按涨跌幅排序的榜单**，翻页期间排序会漂移 → 全市场快照会出现重复/漏行 | ❌ 不做全量轮 |
| `eastmoney_stock_realtime_snapshot` | `push2delay` 延时源，且 BJ 标成 `.SH` | ❌ 排除 |
| `stock_zh_a_spot_tx` | 字段错位（茅台 6.7） | ❌ 排除 |

节流设计（`provider.py` 内实现，**不向 service 层泄漏**）：

| 方法 | 上游行为 | 缓存 | 说明 |
| --- | --- | --- | --- |
| `get_realtime()` | 全市场按 **500 码/请求**分批，≈21 请求/轮 | 整轮结果缓存 **TTL=10s**，并强制**两轮最小间隔 15s**（`_last_round_ts`） | 60s 轮询 + SSE 重绘 + 页面刷新共用同一轮；窗口内重复调用直接返回缓存帧，**不产生上游请求** |
| `get_realtime_symbols(symbols)` | 单请求（≤500 码），只拉缺口 | 按 symbol 记 `(ts, row)`，**TTL=5s** | 详情页 20s 续租、自选补拉都打这里，不放大成全市场 |
| `get_realtime_indices(symbols)` | 同 `tencent_realtime_snapshot`，一次批量 | 复用整轮缓存 | 指数一并覆盖，无需独立接口 |
| 失败 | 单批失败 → 该批缺行 + `warning`；**整轮失败 → 返回上一轮缓存帧 + `warning`（软失败）** | — | 遵守 `docs/plugin-development.md`「`get_realtime` 软失败返回 `[]`，不阻断轮询线程」 |

缓存键规范：进程内 `dict`，键为 `("rt:round",)` / `("rt:sym", symbol)` / `("rt:codes", sha1(逗号连接的升序码))`；值含 `ts`、`payload`。**不上 Redis、不落盘**（单进程部署，`Multi-service` 场景已在 `plugin-development.md` 记为已知限制）。

### D-3 口径映射层归属：**`backend/app/plugins/axdata/mapping.py` 单一出口，纯函数，无网络无 IO**

有且只有这一个文件做换算，`provider.py` 只允许调用它、不允许出现 `/100`、`+ ".SZ"`、`float(` 之类的临时转换。

```python
# backend/app/plugins/axdata/mapping.py
def to_symbol(vendor_code: str | None) -> str | None:      # 唯一代码出口
def to_date(trade_date: str | None) -> date | None          # "YYYYMMDD" | "YYYY-MM-DD" → date
def to_datetime(trade_date: str, minute_time: str) -> datetime | None  # → 北京墙钟 naive
def norm_vol(vol, vol_unit: str | None) -> float | None     # lot→原样；share→/100；未知→None
def norm_pct(pct, *, source_unit: Literal["percent","decimal"]) -> float | None  # percent→/100
def norm_amount(amount) -> float | None                     # 元→元（恒等，只为可测/可断点）
def check_amount_scale(df: pl.DataFrame) -> None            # 断言 median(amount/(close*vol*100)) ∈ [0.5,2]
def daily_from_rows(rows, *, asset_type, source="axdata") -> pl.DataFrame   # 行→canonical 8 列
def minute_from_rows(rows, *, asset_type, source="axdata") -> pl.DataFrame  # 行→canonical 8 列+datetime
def realtime_from_rows(rows) -> list[dict]                  # → get_realtime 行契约
```

`to_symbol` 实现必须**复用 `app/services/symbol_codec.py`**（`bare_code` + `symbol_from_bare`），北交所优先在内；禁止在插件里出现 `.SH/.SZ/.BJ` 字面量拼接（TSP 红线）。校验点：`mine.to_symbol("920085.SH") == "920085.BJ"`。

---

## 3. 文件清单

### 新增（全部在插件目录内，`registry.py` / `capabilities.py` / `loader.py` 零改动）

| 相对路径 | 职责（一句话） |
| --- | --- |
| `backend/app/plugins/axdata/plugin.yaml` | 清单：`runtime: none`、`datasets: [daily, realtime]`（P1 再加 `minute`/`full_minute`）、`check`/`api_key_env: AXDATA_API_TOKEN` |
| `backend/app/plugins/axdata/__init__.py` | 包标记（与 `fuyao/__init__.py` 一致） |
| `backend/app/plugins/axdata/client.py` | 唯一 HTTP 层：`/health`、`/v1/query`（按窗分页 + `meta.count` 截断判定）、`/v1/request/{iface}`、Bearer 鉴权、把 4xx/5xx/超时统一抛 `ProviderRequestError` |
| `backend/app/plugins/axdata/mapping.py` | 唯一口径出口（见 D-3） |
| `backend/app/plugins/axdata/provider.py` | Provider 实现：`get_daily/iter_daily/get_realtime/get_realtime_symbols/get_realtime_indices` + 节流缓存 + `availability()` + `probe_api_key()` + `test_dataset()` |
| `backend/app/plugins/axdata/README.md` | 覆盖范围、口径依据（含 amount 实测证据）、已知限制（分钟历史/新鲜度依赖上游调度） |
| `backend/tests/test_axdata_mapping.py` | 映射层契约测试（纯函数，离线） |
| `backend/tests/test_axdata_provider_daily.py` | 日K 契约测试（fixture 驱动） |
| `backend/tests/test_axdata_provider_realtime.py` | 实时契约 + 节流/缓存测试（假 Client 注入） |
| `backend/tests/test_axdata_provider_minute.py` | 分钟契约测试（P1） |
| `backend/tests/fixtures/axdata/{tables_daily.json,query_daily.json,request_tencent.json,error_502.json,query_empty.json}` | 实测抓包快照，测试不联网 |

### 修改（仅 1 个代码文件，其余是文档/配置）

| 相对路径 | 改动 |
| --- | --- |
| `backend/app/services/quote_service.py` | `_fetch_etf_realtime_via_bridge()` 前加门：`getattr(provider, "covers_etf_realtime", False)` 为真则**跳过 3021 桥补齐**，否则同一轮会出现「axdata 的 ETF + 桥的 ETF」重复行（现有代码在 `records + self._fetch_etf_realtime_via_bridge()` 处无条件追加） |
| `docs/agent-facts.yaml` | 新增 `axdata` 事实块（endpoint 8666、表清单、amount=元、ts_code 同构、minute 无 intraday） |
| `docs/data-source-capability-matrix.md` | 补 axdata 行与覆盖列 |
| `data/user_data/preferences.json` | **运营动作**（不是代码改动）：切 `daily_data_provider`/`realtime_data_provider` 到 `axdata` |
| `backend/.env.example`（若存在同名） | 补 `AXDATA_API_TOKEN=`（留空=本机回环免鉴权） |

---

## 4. 关键接口签名

### 4.1 Provider → TSP（实现 `docs/plugin-development.md` 契约）

```python
class AxDataProvider:
    name = "axdata"
    builtin = True
    covers_etf_realtime = True      # 供 quote_service 跳过 3021 桥（非框架标准字段，仅作能力提示）
    minute_history_days = 5         # P1：AxData minute 上游仅到 2025-01-02 起（实测 2025-01-02 存在）

    def __init__(self, config: AxDataConfig | None = None) -> None: ...
    def close(self) -> None: ...

    # 日K：canonical 8 列，不复权原始价
    def get_daily(self, symbols: list[str], start_time: datetime | None,
                  end_time: datetime | None, asset_type: str = "stock",
                  on_chunk_done: Callable[[int, int], None] | None = None) -> pl.DataFrame: ...
    def iter_daily(self, symbols, start_time=None, end_time=None, asset_type="stock",
                   on_chunk_done=None) -> Iterator[pl.DataFrame]:   # 按 ≤12 交易日窗口产出，每帧 ≤100k 行
        ...
    # 实时：list[dict]，软失败
    def get_realtime(self) -> list[dict]: ...
    def get_realtime_symbols(self, symbols: list[str], *, asset_type: str = "stock") -> list[dict] | None: ...
    def get_realtime_indices(self, symbols: list[str]) -> list[dict] | None: ...
    # 设置页
    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict: ...

def availability() -> tuple[bool, str]: ...                  # plugin.yaml 的 check
def probe_api_key(key: str) -> tuple[bool, str]: ...         # api_key_env 的「先探后存」
```

返回列（与 `app/data_providers/normalizer.py:DAILY_COLS` 严格一致，**多一列都会污染 canonical parquet**，因为 `_persist_daily_chunks` 首写分区不经 `normalize_frame`）：

```
daily   : symbol, date, open, high, low, close, volume, amount
minute  : symbol, datetime(北京墙钟 naive), open, high, low, close, volume, amount(可 null)
realtime: symbol, last_price, prev_close, open, high, low, volume, amount,
          change_pct(小数制), change_amount, amplitude, timestamp(ms), name
```

### 4.2 client.py

```python
class AxDataClient:
    def __init__(self, base_url: str, token: str | None, timeout: float = 10.0): ...
    def health(self) -> dict: ...                                   # GET /health，永不抛（探针用）
    def query(self, table: str, *, fields: list[str], filters: dict | None = None,
              start_date: str | None = None, end_date: str | None = None,
              limit: int = 100_000) -> tuple[list[dict], int]: ...   # 返回 (rows, meta.count)
    def query_paged(self, table: str, *, fields: list[str], filters: dict | None = None,
                    start_date: str | None = None, end_date: str | None = None,
                    page_limit: int = 100_000) -> Iterator[list[dict]]:  # count==limit 时自动切窗，页数上限 500
    def request_interface(self, name: str, *, params: dict,
                          fields: list[str] | None = None) -> list[dict]: ...  # POST /v1/request/{name}
    def close(self) -> None: ...
```

### 4.3 错误语义（对齐 `ProviderRequestError`）

| AxData 表现 | TSP 行为 |
| --- | --- |
| 连接拒绝 / 超时 / 5xx / 401 | `get_daily`/`get_minute` **抛 `ProviderRequestError`**（→ 任务 `stage_errors`，绝不静默空表，AC-8） |
| HTTP 200 且 `meta.count==0`（窗口内确无数据，如停牌/休市） | 返回空 DataFrame（合法语义，记 `debug`） |
| HTTP 200 但 `success!=true` / 结构变化（无 `data` 键） | 抛 `ProviderRequestError` + `ERROR` 日志（不猜） |
| `get_realtime` 任意失败 | 软失败：返回上一轮缓存或 `[]` + `WARNING`，由 `quote_freshness` 标 `stale` |

---

## 5. `pre_close` / `change_pct`：**不派生（本设计最关键的结论变更）**

### 5.1 事实（实测，见 C-1）

`/v1/query` 对 `688610.SH` 20261019（TSP `price_limits.py` 文档里记录的除权日样本）返回：

```
close=79.21  pre_close=80.57  ref_close=80.5716610721188  pct_chg=-1.69
```

对照 TSP 文档：`原始昨收 113.00 / 除权参考价 80.57 / pct_chg=-1.69`。

**结论：AxData 的 `pre_close` 是「交易所除权参考价」（= pct_chg 分母），不是 TSP `kline_daily_ext.pre_close` 的「原始昨收」。** 两者语义不同（TSP 文档明确写 `pre_close` ≠ `ref_close`，差值可达 28pp），而 `pct_chg`、`ref_close` 与 TSP 完全同口径、逐位吻合。

### 5.2 决策

| 场景 | 方案 | 精度影响 |
| --- | --- | --- |
| **P0 日K落盘（canonical `kline_daily`）** | **不派生、不透传**：只返回 8 列。`kline_daily` schema 本就无 `pre_close/change_pct`，`DAILY_COLUMNS`（`data_providers/schemas.py`）在全仓**无任何消费方**（grep 确认），且 `kline_daily_ext` 由独立的按日宽表路径回补（2026-11-13 起即 `axdata_daily_ext`，契约见 `services/kline_ext_schema.py`），与本 provider 无关 | **零**。不存在除法链，不存在除权日误差 |
| **P1 若接管 `kline_daily_ext`** | `AxData.pct_chg`(百分数) → `ext.pct_chg`(百分数) 直接；`AxData.ref_close` → `ext.ref_close` 直接 | **零**，优于现状（lgdb 路径的 `pre_close` 需 `lgdb_recalc_preclose.py` 事后洗数） |
| **TSP 特有 `ext.pre_close`（原始昨收）** | P2 才做，且只在有消费方时做：算法 `pre_close[t] = close[t-1]`（同 symbol 按 date 升序），首日置 `null` | 该列不参与任何计算（TSP 明确规定算涨跌幅用 `pct_chg`、算涨跌停用 `ref_close`），派生错也不产生脏数据 |

### 5.3 边界与表达（若 P2 实施）

- **停牌日**：`filter_halt_days()` 已在 provider 内过滤（`open/high<=0`），因此「前一交易日」指**前一个有成交的交易日**，与 `lgdb_recalc_preclose.py` 口径一致。
- **新股首日 / 窗口首行**：`null`，**不填 `open`**（`lgdb_recalc_preclose` 的 `first.open` 兜底是历史遗留，不复刻）。
- **除权日**：`close[t-1]` 就是原始昨收，定义上精确，无需除权修正。
- 精度：`Float64` 直存，不四舍五入（TSP 只在算 `pct_chg` 时 round 3 位）。

---

## 6. 回退与降级设计

### 6.1 `plugin.yaml` 的 `check` 探针（决定设置页灰显）

```python
def availability() -> tuple[bool, str]:
    """三态：服务不通 / 服务通但库空 / 就绪。永不抛异常。"""
    # 1) GET /health，超时 2s → 不通: "AxData API 未启动 (127.0.0.1:8666)，请启动服务"
    # 2) POST /v1/query {table:daily, limit:1} → 报错: "AxData 已启动但 daily 表不可查: <原因>"
    # 3) 0 行: "AxData 已启动但 daily 无数据（未 ingest?）"
    # 4) 有行: "ok"
```

走 `loader._call_check` → 不可用时**不注册进 `_PROVIDERS`**（`available=False`），设置页卡片灰显并展示原因，`preferences._validated_provider` 回退 `tickflow` 并打 `WARNING`（留痕，不静默）。探针**只在启动/重载时跑**，绝不参与热路径。

### 6.2 运行期降级矩阵

| 故障 | 表现 | 用户可见 |
| --- | --- | --- |
| 未启动（502/connection refused） | 插件灰显不可切换；已切过去的偏好自动回退 tickflow + WARNING | 设置页卡片显示原因；`/api/settings/capability-matrix` 中 `axdata` 落入 `pending` 且带 `status` |
| 运行中挂掉 · 实时 | `get_realtime` 软失败 → 保留上一轮缓存帧 | 行情不白屏，`quote_freshness.state=stale` + `data_date`；不是 500 |
| 运行中挂掉 · 日K/分钟 | `ProviderRequestError` → 同步任务 `stage_errors` 并中止该 stage | 任务状态 `failed` + 明确原因（AC-8：绝不「成功的空表」） |
| 单批失败 / `empty_codes` 非空 | 缺行 + WARNING（样例码） | 该标的走 `quote_freshness=missing`，不伪造价 |
| 鉴权失败 401 | `ProviderRequestError("AxData 鉴权失败")` | 提示配置 `AXDATA_API_TOKEN` |

### 6.3 一分钟回滚

```bash
# 方式 A（推荐，页面）：设置 → 数据源 → 把 daily / realtime 从 axdata 切回 fuyao
# 方式 B（命令行，<60s，无需重启）：
cd /Users/admin/projects/tsp
python - <<'PY'
import json, pathlib
p = pathlib.Path("data/user_data/preferences.json"); d = json.loads(p.read_text())
d.update({"daily_data_provider": "fuyao", "realtime_data_provider": "fuyao"})
p.write_text(json.dumps(d, ensure_ascii=False, indent=2))
PY
# 生效机制：preferences.data_source_stamp() 变化 → quote_service/_fetch_full_market_quotes 内
# 已检查 stamp 并在同一轮内放弃该轮结果；下一轮即走原源。无需重启后端。
# 彻底停用插件：在 plugin.yaml 加 hidden: true 后重启（或直接删掉 backend/app/plugins/axdata/）
```

原源**在设计阶段**保留不动（R-11 只收敛不删除）。**后续变更（2026-11-13/14）**：
用户决策改为「TSP 里所有 LGDB 依赖全部改到 AxData」，`lgdb_fetch.py` 等 17 个
`lgdb_*.py` 已分三批全部删除，代码侧不再有 LGDB 直连。`fuyao` 插件仍保留。

---

## 7. 任务列表（5 条；P0 = T-01~T-04）

### T-01 插件骨架 + 只读 HTTP 客户端 + 探针｜P0
- **做什么**：建插件目录与清单；实现 `AxDataClient`（`/health`、`/v1/query` 分页、`/v1/request/*`、Bearer、错误归一）；`availability()` 三态探针；Provider 空壳（`config.datasets` 正确）。
- **改哪些文件**：`plugins/axdata/{plugin.yaml,__init__.py,client.py,provider.py,README.md}`、`tests/fixtures/axdata/*`
- **依赖**：无（可先于 AxData 常驻开跑，测试全 mock）
- **验收**：① 后端启动后 `/api/settings/capability-matrix` 中 `axdata` 出现在 `daily`/`realtime` 的 `candidates`；② 停掉 AxData 后重启后端，`axdata` 落入 `pending` 且 `status` 含可读原因；③ `client.query()` 对 502 抛 `ProviderRequestError`（`test_client_errors`）；④ `ruff check` 干净。

### T-02 口径映射层（唯一出口）+ 纯函数测试｜P0
- **做什么**：实现 `mapping.py` 全部函数；用 `symbol_codec` 归一代码（**必须含 `920085.SH → 920085.BJ` 用例**）；`norm_vol` 按 `vol_unit` 分支；`norm_pct(percent)`；`check_amount_scale` 断言。
- **改哪些文件**：`plugins/axdata/mapping.py`、`tests/test_axdata_mapping.py`、`tests/fixtures/axdata/query_daily.json`
- **依赖**：T-01（目录存在）
- **验收**：① 用例覆盖 C-1~C-3 三条校准项；② `norm_vol(1_640_276,"lot")==1_640_276`、`norm_vol(164_027_600,"share")==1_640_276`、`norm_vol(x,None) is None`；③ 未声明单位不猜（返回 None 不返回原值）；④ 离线可跑、无网络。

### T-03 `daily` 端到端（P0 主验收，R-02/AC-1/AC-8）｜P0
- **做什么**：`get_daily` + `iter_daily`（按日期窗口分页，`meta.count==limit` 视为截断并切窗，页数上限 500）；`filter_halt_days` 过滤；**只返回 canonical 8 列**；`test_dataset("daily")`。切 `daily_data_provider=axdata` 跑一次真实同步 + 切回。
- **改哪些文件**：`plugins/axdata/provider.py`、`tests/test_axdata_provider_daily.py`、`docs/agent-facts.yaml`
- **依赖**：T-01、T-02
- **验收**：① **AC-1**：`000001.SZ` / `920000.BJ` / `510050.SH` 三只，经 TSP 取到的行数与首末日期 = AxData 直查结果（含 1 只北交所、1 只 ETF）；② **AC-8**：停服后触发日K同步 → 任务 `failed` 且原因含 `AxData`，**无 0 行成功**；③ **AC-4**：切回 `fuyao` 后下一轮取数生效、无需重启；④ 落盘分区列与 `kline_daily` schema 完全一致（不产生 `pre_close` 等多余列）。

### T-04 `realtime` 全品种（G-1 / R-05 / AC-6）+ 去重门｜P0
- **做什么**：`get_realtime`（500 码/批 + TTL=10s + 最小轮间隔 15s）、`get_realtime_symbols`（TTL=5s）、`get_realtime_indices`；`change_pct` 小数制；`timestamp` 用服务端时间；`covers_etf_realtime=True` 并在 `quote_service.py` 加跳过 3021 桥的门。
- **改哪些文件**：`plugins/axdata/provider.py`、`backend/app/services/quote_service.py`、`tests/test_axdata_provider_realtime.py`
- **依赖**：T-01、T-02
- **验收**：① **AC-6**：10 股票 + 10 ETF + 5 LOF 全部 `last_price` 非空，与 `qt.gtimg.cn` 偏差 < 0.5%；② 一轮全市场 60s 内完成，日志证明**同轮内多次调用只打 1 轮上游**（缓存命中计数）；③ 开启 `realtime` 后 ETF 行**不重复**（有无桥补齐都不重复）；④ 停服时 `quote_freshness` 标 `stale` 而非 500。

### T-05 `minute` / `full_minute` 换源（P1：R-07 / R-08）｜P1
- **做什么**：`get_minute` → `core.minute`（`minute_time` 拼北京墙钟；`vol` 手、`amount` 元、可空）；`get_intraday_batch` 实现 `full_minute` 修复轮；`plugin.yaml` 追加两个数据集；**`adj_factor` 本期不声明**（见 RK-6）。
- **改哪些文件**：`plugins/axdata/provider.py`、`plugins/axdata/plugin.yaml`、`tests/test_axdata_provider_minute.py`、`docs/data-source-capability-matrix.md`
- **依赖**：T-03（client/映射已稳定）
- **验收**：① `minute` 取 20261106 `000001.SZ` 得 240 根、`datetime` 为 `09:30~15:00` 北京墙钟；② `full_minute` 当日分区行数 > 0（**前置：AxData 侧当日已 ingest**，否则如实为空并在状态处标注覆盖起点 2025-01-02）；③ 不声明 `adj_factor` 时能力矩阵里 axdata 不出现在该能力候选（避免 RK-6 混链）。

---

## 8. 依赖包

**新增 Python 依赖：0。** 只用 TSP 后端已有栈：`httpx`（fuyao 插件已用）、`polars`、`pyyaml`。走 HTTP 就不需要 `duckdb`/`pyarrow`（那是 B 方案才需要的）。

运维侧（非代码依赖）：AxData 自身 `.venv`（已存在）+ `launchd` 单元常驻。

---

## 9. 共享知识（跨文件约定）

- **代码格式**：AxData `ts_code`（`000001.SZ`/`920000.BJ`）与 TSP `symbol` 同构；但**必须经 `mapping.to_symbol` 过一道 `symbol_codec`**，因为已知 `eastmoney` 接口会把 `920xxx` 标成 `.SH`。裸码只出现在 `filters.ts_code` 之前的入参位置。
- **单位**：`vol`=手（`vol_unit='lot'` 原样；`'share'` /100；未声明→None）；`amount`=**元**（实测，勿 ×1000）；实时 `change_pct`=小数制；`daily.pct_chg`=百分数（不进 canonical，故无冲突）。
- **日期**：AxData `trade_date` 为 `YYYYMMDD` 字符串；TSP `date` 为 `pl.Date`；转换只走 `mapping.to_date`。`minute.datetime` 为北京墙钟 naive。
- **错误语义**：明确失败 → `app.data_providers.base.ProviderRequestError`；实时 → 软失败返回缓存/`[]`；空结果与失败**必须区分**。
- **日志**：`logger = logging.getLogger(__name__)`；每轮/每批一条 `info`（`provider=axdata table=daily window=... rows=...`），失败 `warning`，结构异常 `error`；**URL 与 token 不入日志**。
- **缓存键**：`("rt:round",)`、`("rt:sym", symbol)`、`("rt:codes", sha1(升序码逗号串))`；TTL 常量集中在 `provider.py` 顶部。
- **不写盘**：provider 绝不写 `data/` 下任何文件（缓存只在内存），也不写 AxData 目录。

---

## 10. 测试策略（给 QA 的输入）

| 层次 | 用什么数据 | 是否必须联网 | 覆盖 |
| --- | --- | --- | --- |
| mapping 单测 | 手写 + 真实抓包 fixture | ❌ 离线 | 全部换算与 BJ 归一（T-02 验收） |
| provider 契约单测 | `tests/fixtures/axdata/*.json`（本次实测抓的真包）+ 假 `AxDataClient` | ❌ 离线 | 分页/截断/空页/页数上限/软失败/缓存命中/节流窗口 |
| 端到端 AC-1/AC-6 | **真数据**（AxData 服务在跑） | ✅ | 三只标的行数与首末日期一致；25 只实时非空 |
| 降级 AC-5/AC-8 | 真停服（`kill` uvicorn）或 502 fixture | 两者都跑一遍 | 不许 500、不许成功空表 |
| 回归 | 现有 `test_layering_no_service_to_api.py`、`test_openapi_contract.py` | ❌ 离线 | 新增 import 不得跨层；开放面规则不改（本设计不新增路由） |

必须离线可跑的：T-01~T-05 的全部单测（`uv run --extra dev python -m pytest tests/test_axdata_*.py -q`）。

---

## 11. 待明确事项（需用户拍板）

1. **License（RK-2）**：AxData 为 Research-Only（禁 production/paid service/redistribution）。TSP 若纯个人自用则可接受；若有他人访问，需改为「只借鉴口径、不接代码」→ **会推翻本方案**。**这是开工前唯一必须确认的阻断项**。
2. **AxData 常驻方式**：`launchd` 常驻（推荐）还是每次手动 `start-local.sh`？以及是否把 `AXDATA_API_HOST` 收回 `127.0.0.1`（当前默认对内网开放）。
3. **AxData 盘后增量是否要挂定时任务**：`daily` 最新 20261106 是手动跑的，无定时任务。**不挂的话 `full_minute`「当日非空」（AC-7）无法达成**，且 TSP 日K会滞后一天。
4. **`adj_factor` 是否本期做**（RK-6）：AxData 是**事件表**（茅台 6 行事件，值 1.118/1.24/1.627 单调递增，疑似累积因子），TSP `ex_factor` 期望单事件比值由 pipeline 自建链。**直接换源会指数级放大**。建议：本期不声明该数据集；要做则先按「1 只除权标的逐日核对 + capability 级开关 + 禁止与 fuyao 混用同一标的因子链」单独出一份设计。
5. **`data/user_data/preferences.json` 里 `lgdb` 两条事实**（`docs/agent-facts.yaml` 的 `lgdb.endpoint`/`lgdb.bridge`）在换源后保留为「非默认路径」标注，还是维持原样？

---

## 12. 风险登记（已在设计中消化，勿再当开放问题）

| 风险 | 消化方式 |
| --- | --- |
| 不常驻则 P0 无数据 | T-01 探针把不可用变成「灰显 + 原因」；偏好自动回退并留 WARNING |
| `amount` 被误判千元 ×1000 | 三样本实测证「元」；`check_amount_scale` 断言进 provider + 测试覆盖 |
| 供应商把 BJ 标成 `.SH` | `mapping.to_symbol` 唯一出口 + `920085.SH→920085.BJ` 强制用例 |
| 实时打爆上游 | 缓存 10s + 最小轮间隔 15s + 500 码/批（D-2） |
| `minute` 仅 2025-01-02 起、无盘中直取 | `minute_history_days=5`；状态处标注覆盖起点；不填补 |
| 20M 行全量同步慢 | `iter_daily` 按窗流式（≤100k 行/帧）+ 既有 staging→发布 |
| 与 3021 桥 ETF 重复 | `covers_etf_realtime` 门（T-04） |
| canonical parquet 混入多余列 | 严格只返回 8 列 + T-03 验收④ |
