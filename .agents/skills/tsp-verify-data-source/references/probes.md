# 数据源探针命令（可复制）

> 本文件由 `SKILL.md` 拆出（体积治理）。判据摘要见 SKILL.md，完整命令与实测值在此。

### 1. fuyao —— 快照到底覆盖什么代码段

```bash
cd ~/projects/tsp && backend/.venv/bin/python - <<'EOF'
import json, httpx, collections
key = json.load(open('data/user_data/secrets.json'))['fuyao_api_key']
r = httpx.Client(base_url="https://fuyao.aicubes.cn", headers={"X-api-key": key}, timeout=30
    ).get("/api/a-share/prices/snapshot", params={"offset": 0, "limit": 6000})
items = r.json()["data"]["item"]
print("rows", len(items))
print(collections.Counter(str(i["thscode"])[:3] for i in items).most_common(12))
print("ETF-like:", sum(str(i["thscode"]).startswith(("51","58","15","16")) for i in items))
EOF
```

判据：`rows=5578` 且前缀全是 `300/002/600/603/688/301/000/920/601/001/605/003`，
ETF-like = **0** → 该源不能给 ETF/LOF 实时价，不要再试。

**只看代码段不够**：还要看 `total` 与 `len(item)` 是否相等，不等说明分页未拉完
（`client.snapshot_all()` 已处理，裸调接口时容易漏）。

### 2. TickFlow —— 免费档到底能不能拿实时

```bash
cd ~/projects/tsp/backend && ../backend/.venv/bin/python - <<'EOF'
from app.tickflow.client import get_client
try:
    print("OK", str(get_client().quotes.get(symbols=["510300.SH"]))[:200])
except Exception as e:
    print("ERR", type(e).__name__, str(e)[:200])
EOF
```

判据：`ERR PermissionError 免费服务不支持实时行情数据` → 免费档无实时，别再包一层试。
**注意 import 必须在 `backend/` 下执行**（`from app.*` 依赖该 cwd）。

### 3. gtimg —— 批量上限与字段口径

```bash
cd ~/projects/tsp && backend/.venv/bin/python - <<'EOF'
import httpx, polars as pl
from app.services.gtimg_minute import tsp_symbol_to_gtimg
codes = [tsp_symbol_to_gtimg(s) for s in pl.read_parquet(
    "data/instruments_etf/instruments_etf.parquet")["symbol"].head(300).to_list()]
gt = [c for c in codes if c]
r = httpx.get("https://qt.gtimg.cn/q=" + ",".join(gt), timeout=15,
              headers={"User-Agent": "Mozilla/5.0"})
txt = r.content.decode("gbk", errors="replace")      # 必须 GBK
lines = [l for l in txt.splitlines() if '="' in l and "none_match" not in l]
f = lines[0].split('="')[1].rstrip('";').split("~")
print("http", r.status_code, "parsed", len(lines), "fields", len(f))
print("name", f[1], "last", f[3], "prev", f[4], "vol(手)", f[6], "ts", f[30], "pct%", f[32])
EOF
```

判据：300 只一批 http 200、parsed 与请求数相等、`len(f) >= 33`（实测 88）。
**只发一个有效代码看不出批量问题** —— 一次全无效代码会返回单个
`v_pv_none_match="1"` 行（实测 300 个假代码 → 21 B + HTTP 200），
这正是「假成功」的形态。

### 4. ~~LGDB~~ —— 表里有没有、当日键是否存在（**已下线，仅存档**，端点现不可达）

读服务在 **NAS（`10.10.10.10:7899`）**，`.15` 的 7899 已停止、不要再探。

```bash
# 表存在性 + 规模（全表 len 实测约 10s，--max-time 给足）
curl -s --max-time 60 "http://10.10.10.10:7899/?cmd=len&t=%E6%97%A5k&json=1"; echo
# 取字典序末键（正确姿势），不要硬拼当日键
curl -s --max-time 15 "http://10.10.10.10:7899/?cmd=keys&t=%E5%9F%BA%E9%87%91%E5%87%80%E5%80%BC&json=1" | tail -c 300
# 日期键格式是 YYYYMMDD 不是 YYYY-MM-DD，带横线必然返 []
curl -s --max-time 15 "http://10.10.10.10:7899/?cmd=get&t=%E6%97%A5k:513100:20261030&json=1"
```

判据：`len` 返回整数 → 表存在；`get` 当日键返回 `[]` 是**正常**，不是故障。
「偶发 0 字节 body」是 `docs/data-structure.md` §三 登记的第四坑；**本轮 20 次连发实测 0 次复现**
（20/20 正常），说明它是低频问题 —— 代码仍必须带重试，但**不要拿它当作「探针失败」的第一解释**，
先怀疑表名/key 拼错。

### 5. ~~LGDB 适配层（3021）~~ —— 已随 LGDB 下线停用（**仅存档**）

TSP 的 `data/data_sources/lgdb.yaml` 走 `.10:3021` 的 `lgdb-tsp-bridge`，**不是直连 `.15:7899`**。
这一层是 **POST + JSON**：

```bash
curl -s -X POST http://10.10.10.10:3021/minute -H 'Content-Type: application/json' \
  -d '{"symbols":["600519.SH"],"start_time":"2026-10-21 09:30:00","end_time":"2026-10-21 15:00:00"}'
```

**三种姿势必须分清**（2026-10-23 实测，我踩过第一种）：

| 姿势 | 返回 | 别误判成 |
| :--- | :--- | :--- |
| `GET /minute?symbol=...` | **404** | 「适配层没部署」 |
| POST 但传 `start`/`end` | **400** `Missing required fields: symbols, start_time, end_time` | 「参数格式变了」 |
| POST 传 `symbols/start_time/end_time` | **200** + `{"data":[...]}` | ✅ 这才是通的证明 |

端点全集：`/daily` `/minute` `/adj_factor` `/moneyflow` `/realtime`。
