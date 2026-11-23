## 判「某个标的属于哪类资产」：看维表，不看代码段

TSP 的资产分类**只由维表决定**（`repository.py::resolve_asset_type`）：

```python
if symbol in get_etf_symbol_set():   return "etf"     # ← 只看 instruments_etf
if symbol in get_index_symbol_set(): return "index"
return "stock"                                       # 兜底
```

所以「LOF 算股票还是 ETF」不是靠代码段猜的，**是维表里有没有它**。

| 维表 | 路径 | 行数 | 决定 |
|---|---|---|---|
| 股票 | `data/instruments/instruments.parquet` | 5888 | 默认归 `stock` |
| **ETF/LOF** | `data/instruments_etf/instruments_etf.parquet` | **2037** | 在此表内 → `etf` |
| 指数 | `data/instruments_index/instruments_index.parquet` | 599 | 在此表内 → `index` |

**2026-10-23 已把 383 只 LOF 并入 `instruments_etf`**（`asset_type="etf"`），所以 LOF 现在走 ETF 链路。

判定某标的归类的最快方法：

```bash
cd ~/projects/tsp && backend/.venv/bin/python -c "
import polars as pl
etf = pl.read_parquet('data/instruments_etf/instruments_etf.parquet')
print('在 ETF 表:', '501225.SH' in set(etf['symbol'].to_list()))
"
```

## 名称从哪来：本地维表优先（LGDB 已下线）

TSP 的名称**都在三份维表的 `name` 列**。LOF 曾经是例外（不在任何维表里），
当时补名只能取 LGDB 日K 行自带的 `name` —— **2026-11-22 起 LGDB 已下线，此路不通**，
LOF 名称请查 `data/instruments_etf` 或 AxData（`127.0.0.1:8666`）。以下命令仅存档：

```bash
# ✅ 直连 NAS 7899 的 cmd=get 才带 name 字段
curl -s "http://10.10.10.10:7899/?cmd=keys&t=%E6%97%A5k:501225&json=1"   # 取末键
curl -s "http://10.10.10.10:7899/?cmd=get&t=%E6%97%A5k:501225:20261030&json=1"
# ❌ 走适配层 3021 的 /daily 不返回 name
```

⚠️ （历史）LGDB 偶发返空 body，取值必须带重试。**现 LGDB 端点不可达，本节命令已失效。**


## 分钟K 的资产分流：为什么 ETF/LOF 也必须走实时

`fetch_minute_single` 的 gtimg 前置源原限定 `asset_type == "stock"`，导致 ETF/LOF 的盘中分时
只能走 lgdb 适配层（**该层已随 LGDB 下线停用**）—— 而 lgdb 对 LOF 覆盖残缺（停牌/低流动性标的当天无键），
盘中查 LOF 分时直接返空。

**原则（2026-10-23 用户定）**：交易期间的分钟数据一律走实时，股票与 ETF/LOF 走**同一条链路**。
不要用「根数阈值」去区分低流动性与停牌 —— 停牌标的近期根数也少，会被误判成正常。

放开到 `asset_type in ("stock", "etf")` 后：
- 交易期间 → ETF/LOF 走 gtimg 实时，与股票一致
- 停牌/当日无成交 → 如实返空（源头确实无数据），不再靠猜
- 历史 → 仍读本地落盘分区

### 判断「低流动性」vs「停牌」的唯一可靠信号

**日K 有无**，不是分钟根数：

| 现象 | 日K | 判定 |
|---|---|---|
| 分钟根数少 + 日K **有** | 有 | 正常交易、低流动性（分钟少是正常的） |
| 分钟根数少 + 日K **空** | 空 | 停牌/当日无成交 |

实测（2026-10-21，LOF 根数<216 的 116 只）：104 只日K 有（低流动性）、12 只日K 空（停牌）。
（历史口径，LGDB 已下线）lgdb 侧 `日k:<code>:<date>` 为空即当日无成交。

### gtimg 对 LOF 的覆盖（2026-10-23 实测）

383 只 LOF 中 **364 只当日有数据**（中位数 228 根），19 只当日无成交
（源最后一根在 10-19~10-22，即连续数日无成交的真实标的，不是数据延迟）。

### ~~别用 len 查 LGDB 的通配表名~~（LGDB 已下线，仅存档）

`?cmd=len&t=分钟k:501225:20261021*` 恒返 0 —— **len 不支持通配符**。
要查某日分钟数用 `?cmd=vals&t=分钟k:<code>:<YYYYMMDD>*`（返回 msgpack 二进制，非 JSON），
或 `?cmd=keys&t=分钟k:<code>` 后自己按日期前缀筛。
