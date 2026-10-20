# LGDB 统一读写 Helper（Step 1 交付）

服务：LGDB `http://10.10.10.10:7899`
HTTP：`get / vals / keys / len` 只读
写入/删除：必须在 `10.10.10.10` 远端通过 `pybao/stock_sdk.py` 的
`rd.set / rd.delete / pipe.mset` 执行

本步骤只交付读写 helper、表结构约定和 smoke test，不改 `db.py`、
`remote_conn.py` 或任何采集脚本，也不接入现有实盘/采集管线。

## 文件

| 文件 | 用途 |
|---|---|
| `scripts/lgdb_client.py` | 统一客户端：`get/vals/set/mset/delete` |
| `scripts/lgdb_schema.py` | 9 个迁移组 / 11 张物理表结构常量 |
| `scripts/lgdb_smoke_test.py` | 真实 set -> get/vals -> delete 冒烟测试 |

迁移文档里的 `9 张表` 实际对应 11 张物理表：最后一组“同花顺采集”包含
`ths_auction_anomaly`、`ths_big_order_flow`、`ths_watchlist` 三张表。
本 helper 按 9 个迁移组定义，但 smoke 对 11 张物理表逐张验证。

## 本机调用

必须使用已授权内网访问的 venv：

```bash
cd ~/projects/trading
scripts/.venv/bin/python scripts/lgdb_smoke_test.py
```

代码示例：

```python
from lgdb_client import LgdbClient

client = LgdbClient()

# HTTP 读
client.get("每日板块", "2026-08-26", "881121")
client.vals("每日概念", "2026-08-26")

# SSH + SDK 写/删
client.set(
    "每日板块",
    "2026-08-26",
    "881999",
    {
        "date": "2026-08-26",
        "sector_code": "881999",
        "sector_name": "测试板块",
        "change_pct": 0.0,
        "amount": 0.0,
        "source": "smoke",
    },
)
client.delete("每日板块", "2026-08-26", "881999")

# 批量管道写入
client.mset([
    {
        "table": "每日板块",
        "keys": ["2026-08-26", "881001"],
        "value": {"date": "2026-08-26", "sector_code": "881001", "change_pct": 0.1},
    },
    {
        "table": "每日两融",
        "keys": ["2026-08-26"],
        "value": {"date": "2026-08-26", "sh_balance": 1.0, "sz_balance": 1.0, "total_balance": 2.0},
    },
])
```

写入失败会抛 `LgdbError`；HTTP 400、HTTP/SSH 超时、远端 SDK 异常都会转成
`LgdbError`。客户端不会打印或传输任何凭据。

## 远端 SDK 直连

在 `10.10.10.10` 本机验证 SDK：

```bash
ssh fnos-z5
cd /vol1/1000/data/digital/stockdb
python3 - <<'PY'
import sys
sys.path.insert(0, "pybao")
from stockdb import rd

# 中文表名、两层 key、嵌套 dict
rd.set("每日板块", "20991231", "SMOKE", {"change_pct": 1.0, "nested": {"ok": True}})
print(rd.get("每日板块", "20991231", "SMOKE"))
rd.delete("每日板块", "20991231", "SMOKE")
PY
```

本机 helper 的 SSH 路径默认使用 `~/.ssh/config` 别名 `fnos-z5`，远端 SDK
路径默认 `/vol1/1000/data/digital/stockdb/pybao`。可用环境变量覆盖，且不带
密码/密钥参数：

```bash
export LGDB_URL=http://10.10.10.10:7899
export LGDB_SSH_HOST=fnos-z5
export LGDB_SDK_DIR=/vol1/1000/data/digital/stockdb/pybao
```

## 表结构约定

HTTP 新式路径：`?cmd=get&t=<LGDB表>:<key>[:<key2>]`

LGDB 实测最多两层 key。原 DuckDB 主键超过两列时，剩余主键压缩进第二层 key：

| LGDB 表 | DuckDB 源表 | key 结构 | 主要字段 |
|---|---|---|---|
| 每日板块 | daily_sectors | date, sector_code | sector_name, change_pct, amount, source |
| 每日概念 | daily_concepts | date, concept_code | concept_name, change_pct, amount, source |
| 每日大盘 | daily_market | date, index_code | close, change_pct, volume, amount, source |
| 每日情绪 | daily_sentiment | date | limit_up_count, limit_down_count, broken_up_count, strong_count, activity_score |
| 每日龙虎榜 | daily_lhb | date, code:reason | name, close, chg_pct, net_buy |
| 每日两融 | daily_margin | date | sh_balance, sz_balance, total_balance |
| 基金净值 | etf_nav | code, date | nav, acc_nav, source, created_at |
| 资金流水 | user_account_ledger | date, seq | trade_date, code, action, qty, price, cash_balance, position_balance, ... |
| 同花顺竞价异动 | ths_auction_anomaly | date, market:ts:code | price, amount, name, anomaly_type, updated_at |
| 同花顺大单 | ths_big_order_flow | code, ts:amount:direction | volume, bid_price, ask_price, updated_at |
| 同花顺自选 | ths_watchlist | group_id, code | group_name, updated_at |

完整字段和类型见 `scripts/lgdb_schema.py`。

`资金流水` 原表没有业务主键。实测现有 14 个值列组合无重复，迁移时用原
DuckDB `rowid` 顺序生成 `seq`，key 定为 `(date, seq)`，保证幂等覆盖并保留原导入顺序。

## 已验证

2026-08-26 实跑：

```text
scripts/.venv/bin/python scripts/lgdb_smoke_test.py
SMOKE RESULT: PASS (11 physical tables + mset pipeline)
```

冒烟覆盖：11 张物理表各 `set` 一条记录、`get/vals` 读回并比较 dict、
`delete` 清理；随后 `pipe.mset` 批量写 3 条并读回清理。跑完后在远端用
`rd.keys(表, "*")` 复核 11 张表 `len=0`，无测试数据残留。

对应 DuckDB 源表基线（查询时间 2026-08-26，来源
`http://10.10.10.10:8000/api/sql`）：

| 源表 | count |
|---|---:|
| daily_sectors | 57690 |
| daily_concepts | 232436 |
| daily_market | 1926 |
| daily_sentiment | 16 |
| daily_lhb | 42744 |
| daily_margin | 39 |
| etf_nav | 34568 |
| user_account_ledger | 1902 |
| ths_auction_anomaly | 1715 |
| ths_big_order_flow | 121 |
| ths_watchlist | 146 |

这些 count 是 Step 2 做全量迁移时的 baseline，不表示本 helper 已回填数据。
