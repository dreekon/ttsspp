---
name: tsp-wire-mcp-tool
description: 给 MCP 桥加/改工具、或把 TSP 接口接进 DSH 时用（含「mcp__tsp__ 工具缺失/不见了」「MCP 返回体异常大」「改了 server.py 不生效」「cordis.patch.yml 写了没反应」）。含 insert 语法坑（带 id 无 insert 会被当覆盖后静默跳过）、改 .py 后子进程不重建、参数名不符被静默忽略导致返回体差 10 倍。
whenToUse: 要新增 mcp__tsp__* 工具、改已有工具的参数名或描述、把面板另一个开放端点包成 AI 可调用工具时。也适用于排查「MCP 工具能调但返回体异常大」。
---

# 给 TSP 加 MCP 工具

## 触发条件

- 要把某个**已在开放面**的端点包成 AI 工具
- 已有 MCP 工具返回体过大、参数不对、描述误导
- MCP 桥注册失败 / 工具消失 / 改了代码不生效

**不要**用它开放端点本身 —— 端点不在 `api_gateway._RULES` 里时，先按
`tsp-add-open-endpoint` 加规则，再回来包工具。顺序颠倒会得到一堆 403。

## 三层结构（先搞清改哪一层）

```
AI 客户端 ⇄ stdio JSON-RPC ⇄ mcp-server（本仓库 mcp-server/）⇄ HTTP + Bearer ⇄ 面板网关
```

| 层 | 位置 | 管什么 |
| :--- | :--- | :--- |
| 工具定义 | `mcp-server/src/tsp_mcp_server/server.py` | 工具名、**参数名**、docstring（模型看它决定怎么调） |
| 权限裁决 | `backend/app/services/api_gateway.py` `_RULES` | 该端点对 Token 开不开、归哪个 scope |
| 客户端接线 | `~/.dsh/profiles/web/cordis.patch.yml` | command / cwd / serverName（**不在仓库里**） |

Token 明文**不进 yml**：`~/.dsh/secrets/tsp-mcp.env`（0600）→ 由
`~/.local/bin/tsp-mcp-bridge` 读取后 exec 启动。仓库改动可提交，接线不可提交。

⚠️ `server.py` 里 `BASE = os.environ.get("TSP_BASE", <上游文档的旧端口示例>)` —— **这个默认值是错的**
（本实例 TSP 在 **8888**，默认值是旧版本遗留）。`~/.dsh/secrets/tsp-mcp.env` 已 `export TSP_BASE=http://127.0.0.1:8888`，
**重建桥或换机器时必须照抄这三行**，漏了就是所有工具返回「连接失败」。同理 `TSP_TOKEN` / `TSP_SCOPES` 也只从环境来，默认 scope 仅
`read:market,read:ext,read:analysis`（不含 `run:backtest`、`write:ext`、`write:config`）。

工具注册方式是 **`@mcp.tool()` 装饰器包在 `if _has(scope):` 分支里**（不是声明式清单），加工具就照抄相邻
工具的形状；`_has()` 决定「暴露不暴露」，网关 `_RULES` 决定「能不能调」——两层别混。

## 关键判定一：参数名必须与后端 Query 名一致

**未知参数会被静默忽略**，不报错、不警告，直接回落到后端默认值。

实测（`/api/kline/daily`，后端签名 `days: int = Query(120, ge=10, le=2000)`）：

| 请求 | 返回行数 | 字节 |
| :--- | :--- | :--- |
| `?limit=5` | **80**（默认 120 自然日） | **141 KB** |
| `?limit=120` | 80 | 141 KB |
| `?days=10` | 8 | 14 KB |
| `?days=120` | 80 | 141 KB |

上游 `get_kline` 传的是 `limit` → 永远 80 根、141KB，**差 10 倍**。
每根约 60 个指标字段、单根近 2KB，对 token 是纯浪费。

**所以**：写工具前先读后端签名，确认 Query 参数名。

```bash
grep -n "@router.get(\"/daily\")" -A6 backend/app/api/kline.py
```

同一坑在指数日K（`days`）、分钟K（`limit` 确实存在）上都要逐端点确认，
**不要凭「看起来像」推断**。

## 关键判定二：改完 .py 不会自动生效

DSH 的 HMR 只重载**插件**，**不重置 MCP 子进程**。改 `server.py` 后工具仍跑旧代码。

```bash
pgrep -fl tsp-mcp-server          # 看旧进程
kill <pid>                        # 杀掉，mcp-client 会按 reconnect 策略重建（约 6 秒）
sleep 8 && pgrep -fl tsp-mcp-server   # 新 pid 且启动时间晚于改动时间才算生效
```

reconnect 默认 `enabled: true / initialDelayMs: 500 / maxAttempts: 10`
（`dsh-mcp-client` 的 `RECONNECT_DEFAULTS`）。连续失败 10 次会放弃并注销该命名空间下所有工具。

## 加一个工具的完整步骤

### 1. 确认端点在开放面（否则先加规则）

```bash
cd ~/projects/tsp && grep -n "\"GET\", \"/api/" backend/app/services/api_gateway.py | grep <你的端点>
```

没有命中就停 —— 先走 `tsp-add-open-endpoint`。**注意写全路径不写前缀**。

### 2. 在对应 scope 块内加工具

`server.py` 按 scope 分块（`if _has("read:market"):` …）。工具必须放对块，
否则声明的 scope 没开时该工具根本不会注册。

```python
    @mcp.tool()
    def get_s10_premium() -> str:
        """S10 池 ETF/LOF 溢价快照 (按溢价降序)。

        每项含 code/name/last/nav/premium_pct/status。status: warn=越阈值关注,
        strong=强势档, ok=正常, stale/no_data=净值缺失或过期。
        溢价 = (现价 - T-1 净值) / 净值。
        """
        return _call("GET", "/api/s10/premium")
```

docstring 是**给模型看的接口契约**，必须写清：

- 每个参数的单位与语义（`days` 是自然日窗口不是根数）
- 返回体的关键字段与枚举值（`status: warn/strong/ok/stale/no_data`）
- 体量边界（「单根近 2KB，窗口宜小」），否则模型会用默认值拉爆上下文

### 3. 本地验证（不依赖 DSH）

```bash
cd ~/projects/tsp/mcp-server && set -a && . ~/.dsh/secrets/tsp-mcp.env && set +a \
  && .venv/bin/python smoke_test.py
```

期望 `SMOKE PASS`，且 `tools (N)` 里出现新工具。
`smoke_test.py` 走完整 JSON-RPC（握手 → tools/list → tools/call），比直接 curl 面板更能证明桥是通的。

### 4. 让 DSH 重建子进程

见上「关键判定二」。工具名形如 `mcp__tsp__get_s10_premium`（`mcp__<serverName>__<工具名>`）。

### 5. 若需要新接线（首次接入/换 Token/换 scope）

改 `~/.dsh/profiles/web/cordis.patch.yml`，**必须用 `insert` 形式**：

```yaml
- insert:
    - id: mcp-tsp
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: tsp
        transport: stdio
        command: /Users/admin/.local/bin/tsp-mcp-bridge
        args: []
        cwd: /Users/admin/projects/tsp/mcp-server
        toolCallTimeoutMs: 120000
        failOnStartupError: false
```

cwd 是 `mcp-server/`（`tsp-mcp-server` 从该目录的 `.venv` 起）。
`serverName` 必须是 `[A-Za-z0-9_-]{1,32}` 且**全局唯一**（重复会让同名工具注册冲突）。

## 两个必踩的接线坑

1. **带 `id` 但不带 `insert` = 覆盖已有行**
   想新增却写成普通行，会被当成 patch 已有 entry → 报 `entry not found` → **静默跳过**，配置看着写对了但没生效。
   新增一律 `- insert:` + 增加一层缩进。
2. **换 Token 后要同时重建子进程**
   env 文件由 bridge 脚本读取，子进程继承的是**启动那一刻**的环境。只改 env 不重启 = 仍用旧 Token。

## 常见错误

| 症状 | 原因 |
| :--- | :--- |
| 工具返回值巨大 | 参数名与后端 Query 不符，落回默认窗口 |
| 改了 `server.py` 没变化 | 子进程未重建（HMR 不重置子进程） |
| 工具整批消失 | reconnect 连续失败 10 次，已注销命名空间 |
| `mcp-tsp` 显示 active 但没工具 | `failOnStartupError: false` 吞掉了启动错误，看 dsh 日志 |
| 调用返回 `HTTP 403` | 端点不在 `_RULES`；或 Token 没勾该 scope |
| 调用返回 `HTTP 401` | 不是故障：未登录/Token 无效，先查 `api_tokens.json` 的哈希记录 |
| 明文 Token 写在 yml 里 | 违规。必须走 0600 env 文件 + bridge 脚本 |

## 边界

- **不包** `paper:trade`（模拟盘下单）—— 不把下单交给 AI
- **不包** SSE 流端点给裸 Token（`EventSource` 带不了 `Authorization` 头）
- 工具只做「参数搬运 + 错误可读化」，**不在 mcp-server 里写业务逻辑**（权限与契约的唯一权威是面板网关）
