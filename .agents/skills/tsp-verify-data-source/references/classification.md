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

## 名称从哪来：本地维表没有的，才去 LGDB

TSP 的名称**都在三份维表的 `name` 列**。但 LOF 曾经是例外（不在任何维表里），
补名时只能取 LGDB 日K 行自带的 `name`：

```bash
# ✅ 直连 .15:7899 的 cmd=get 才带 name 字段
curl -s "http://10.10.10.15:7899/?cmd=keys&t=%E6%97%A5k:501225&json=1"   # 取末键
curl -s "http://10.10.10.15:7899/?cmd=get&t=%E6%97%A5k:501225:20261020&json=1"
# ❌ 走适配层 3021 的 /daily 不返回 name
```

⚠️ LGDB 偶发返空 body，取值**必须带重试**（实测单次失败率不低）。
