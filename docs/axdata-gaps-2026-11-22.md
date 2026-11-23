# axdata 日K 源端缺口（2026-11-22 提出，TSP 侧无法修补）

> 本轮 TSP 从 axdata 全量重灌日线与分钟线时发现。两处均为**源端 `daily` 表缺记录**，
> 不是 TSP 侧过滤或落库问题——同一批代码对其他品种、其他日期都正常。

## 背景

- axdata：`127.0.0.1:8666`，`data/core/table=daily/parquet/<年>/part.parquet`
- TSP 侧读取路径：`AxDataProvider.iter_daily(asset_type=...)`（`backend/app/plugins/axdata/provider.py`）
- 复查命令统一用 `POST /v1/query`，`table=daily`，`fields=[ts_code,trade_date,close,vol,amount,source,vol_unit]`

## 缺口 1：2026-11-10 有 25 只 LOF 整日缺失

**现象**：这 25 只在 11-09 和 11-11 都有记录，中间的 **11-10 完全没有行**。11-10 是正常交易日
（当日 `daily` 表共 7,746 行、其中基金类 2,114 只）。查询 11-09~11-11 三天，这批代码
11-09 返 25 行、11-11 返 25 行、**11-10 返 0 行**。

**完整 25 只**：

```
160622.SZ 160921.SZ 160925.SZ 161219.SZ 161233.SZ 161729.SZ 161820.SZ
161834.SZ 162108.SZ 162414.SZ 162712.SZ 163819.SZ 163821.SZ 166008.SZ
167501.SZ 168102.SZ 169105.SZ 169106.SZ 501051.SH 501071.SH 501088.SH
501091.SH 501186.SH 501212.SH 501222.SH
```

**实测**：

| ts_code | 11-06 | 11-09 | 11-10 | 11-11 | 11-12 | 11-13 |
|---|---|---|---|---|---|---|
| 501088.SH | 0.768 / 894 | 0.768 / 66 | **无** | 0.768 / 60 | 0.766 / 2 | 0.766 / 0 |
| 160622.SZ | … | … | **无** | … | 1.138 / 9 | 1.135 / 12 |

（数值为 `close / vol`）

**我们的旧库有这天的记录**（LGDB 源），重灌后这 25 只 11-10 的行消失，故判定为 axdata 缺而不是我们丢。

## 缺口 2：11-13 之后停止更新的新上市 ETF（13 只）

**现象**：这批 ETF 在 11-11 ~ 11-13 有 2~3 行，之后**再也没有任何行**，而它们在
`stock_basic` / 维表里是 `status=listed` 的正常上市品种。

**样本代码**：

```
158088.SZ(电池博时)  561973.SH(金属博时)  562203.SH(嘉实质量)  562723.SH(电网TH)  588563.SH(双创智AI)
520803.SH(港股汽车)  562403.SH 562423.SH 562713.SH
还有 4 只是 status=placeholder 的认购款，可忽略
```

**实测（158088.SZ / 562723.SH / 588563.SH）**：axdata 只有 2026-11-11 ~ 11-13 三行，
11-14 ~ 11-20 全部无行；同期其它 ETF 正常。

**推测**：这 5 只 `listed` 状态是新上市品种，但 axdata 的日K采集在上市后第 3 天停止跟踪
（可能是采集清单在上市当天建立一次、之后未刷新；或 tdx/tencent 源对该代码返回空未被回退到其他源）。
建议核对 `daily` 采集的品种清单刷新逻辑。

## 复现脚本

```bash
cd ~/projects/axdata && python - <<'EOF'
from datetime import date
import httpx
BASE = "http://127.0.0.1:8666"

def q(codes, start, end):
    r = httpx.post(f"{BASE}/v1/query", json={
        "table": "daily",
        "fields": ["ts_code", "trade_date", "close", "vol", "amount", "source"],
        "start_date": start, "end_date": end,
        "filters": {"ts_code": codes},
        "limit": None,
    }, timeout=60)
    r.raise_for_status()
    return r.json()["data"]

# 缺口 1
print(q(["160622.SZ", "501088.SH", "160921.SZ"], "20261109", "20261111"))
# 缺口 2
print(q(["158088.SZ", "561973.SH", "588563.SH"], "20261110", "20261120"))
EOF
```

## 影响

- 缺口 1：TSP 侧 11-10 的 ETF 日K 少 25 行（占总行数 1.1%），enriched/分钟不受影响。
- 缺口 2：这 13 只 ETF 在 TSP 里自 11-14 起没有日K，前端行情/指标为空。若上游不补，
  TSP 侧只能等它们下次出现在源里。

## 补充（供上游参考）：零成交行的 vol_unit 口径

同期观察到 tdx 源对 **零成交但有价格** 的行写 `vol=0, amount=0, vol_unit='lot'`，
价格沿用上一交易日收盘。这类行我们已确认需要保留（否则当日分区会少品种）。如果上游
打算在 `daily` 里统一清理零成交行，请先告知，我们再调整消费侧。

---

## 缺口 3：两融没有落盘路径（接口有、采集器没有）

**结论**：不是「axdata 没有两融接口」，是**没接采集**。三处事实需要分开看：

| 层 | 现状（2026-11-22 实测） |
|---|---|
| 目录/接口 | 有。`eastmoney_margin_trading`（个股明细，catalog + adapter 齐全，$0.1$ 元/kg）、`stock_margin_trading_tdx`（TDX F10，仅目录）、`eastmoney_margin_market_tdx`（两融汇总，仅目录） |
| source_request 实测 | 可用。`600519.SH` 11-10~11-20 返回 9 行、最新 **20261120**；单股返回 `total_count` 与 `total_pages` |
| 落盘表 | **没有**。`data/core` 16 张表与 TSP 侧 `AXDATA_TABLES` 均无两融 |

**「最新只到 2026-11-05」的真实来源**：这是 TSP 的 LGDB 存量表 `每日两融`
（= `daily_margin`，85 行）的最后写入日，不是上游数据的最后日期。上游当天
（11-20，周五；本文写作时 11-22 周日）仍有当日数据。日报原先拿这个存量表当判据，
把「LGDB 写不进去」误读成「两融停更」，2026-11-22 已改为判东方财富市场级报表。

**东方财富市场级报表（两融余额，替代 LGDB `每日两融` 的首选）**

```
GET https://datacenter-web.eastmoney.com/api/data/v1/get
    ?reportName=RPTA_RZRQ_LSHJ&columns=ALL&source=WEB
    &sortColumns=DIM_DATE&sortTypes=-1&pageNumber=1&pageSize=N
```

- 覆盖：2010-03-31 起，4,041 个交易日（`RZRQYE` = 两市融资融券余额）。
- 最新：2026-11-19（11-20 当日收盘后仍未见，11-20 个股级明细已有 → 市场级晚于个股级发布）。
- **该报表不支持日期过滤**：`filter=(DIM_DATE>='...')` 会被静默忽略并返回首页全量，
  只能靠 `sortColumns=DIM_DATE&sortTypes=-1` 首页取最新。`pageSize` 实测上限 800
  （请求 1000 返回 800）。
- 字段即个股级 `RPTA_WEB_RZRQ_GGMX` 的市场汇总：`RZYE` 融资余额 / `RQYE` 融券余额 /
  `RZRQYE` 合计 / `RZMRE` / `RZCHE` / `RZJME` / `RQYL` 等。

**个股级明细分页的陷阱**：`RPTA_WEB_RZRQ_GGMX` 带 `SCODE` 过滤时翻页正常
（`000001` 单键 4,026 行，`pageSize=200` 逐页翻全）；**不带代码、只按日期过滤时
分页结果重叠**——同一页重复请求会返回不同行、翻页会撞见空页（`pageSize=500`
实测第 1 页 500 行、第 2 页空、`sortColumns=DATE` 也修不好；改
`sortColumns=DATE,SCODE&sortTypes=-1,-1` 才变成稳定的 9 页）。全市场日快照 4,491 行
（11-19），其中 SH 3,812 / SZ 679，含 SH 基金 13 只；北交所不在该报表内。

**补采集之前必须先解决的口径问题**（各源覆盖互不相同，混在一起会重复计数）：

| 源 | 覆盖 | 结论 |
|---|---|---|
| 东方财富个股级 | 沪/深个股 + 13 只 SH 基金，**无北交所** | 两市合计能对上一个「沪深」口径 |
| TDX `stock_margin_trading_tdx` | 字段仅 `margin_net_buy`/`margin_balance`/`short_balance`，无买入/偿还拆分 | 可交叉验证「融资余额」，不能当主源 |
| akshare `macro_china_market_margin_sh/sz` | 只到 **2026-11-05** 后停 | 与旧 LGDB 表同源，不可作为接续源 |
