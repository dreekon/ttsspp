---
name: tsp-add-open-endpoint
description: 要给开放接口加端点、或 Token 调某端点返 403 时用（含「想用 MCP/脚本访问某 API」「改 api_gateway 的 scope 规则」「开放面测试变红」）。含必须全路径不能用前缀（写 /api/s10 会连带放开 /config 写端点）、契约快照要同步、只断言「开了」不够必须同时断言「没开」。
whenToUse: （仅前端 UI 展示，不进入模型 catalog；真正的触发词已并入 description）
---

# 给 TSP 开放面新增端点

## 触发条件

- 外部（Token / MCP / 脚本）调用某端点返回 **403**，但面板 UI 能用 → 该端点不在网关规则表里
- 需要调整已有端点的 scope 归属
- 要给二开功能（如 S10）开放只读数据

**不要**用它来开放：管理面（设置、数据同步、扩展表结构）、写端点（POST config 类）。那些是刻意的设计边界。

## 关键判定：全路径 vs 前缀

`api_gateway.required_scope()` 的匹配语义是：

```python
path == prefix or path.startswith(prefix.rstrip("/") + "/")
```

所以规则表里写前缀**会连带命中其下所有子路径**。

| 写法 | 结果 | 判定 |
| :--- | :--- | :--- |
| `("GET", "/api/s10", "read:market")` | 连带放开 `GET /api/s10/config` | ❌ **危险** |
| `("GET", "/api/s10/premium", "read:market")` | 只命中 premium | ✅ 正确 |

**规则：只开你需要的那一个全路径。** 同一前缀下有写端点时（如 `/config` 的 POST），前缀写法等于把写权限交给只读 Token。

先确认目标前缀下还有什么：

```bash
grep -n "@router" backend/app/api/<模块>.py
```

## 步骤

### 1. 定位规则表

`backend/app/services/api_gateway.py` 的 `_RULES`（顺序敏感，具体规则在前）。

scope 全集在 `backend/app/services/api_tokens.py` 的 `SCOPES`（**8 个，含 admin 外的全部**，抄之前先看一眼，别凭记忆）：
`read:market` / `read:ext` / `write:ext` / `read:analysis` / `run:backtest` / `paper:trade` / `push:wb` / **`write:config`**。

**scope 选择**：行情价格类 → `read:market`；策略/回测结果/环境/告警/只读配置 → `read:analysis`；扩展表 → `read:ext`；写「代码或密钥」（仓位策略源码、配置备份 apply）→ `write:config`，**绝不复用 `write:ext`**。不要为单点需求随意新开 scope（新开要同步改前端 `ApiTokens.tsx`、`docs/`，并说明为何不能复用现有档）。

### 2. 加规则并写清理由

```python
# 二开扩展 (app/api/<模块>.py): <一句话说明>
# 刻意只开 <路径> 全路径, 不开 /api/<前缀> : 前缀匹配会连带命中 <危险子路径>。
("GET", "/api/<模块>/<端点>", "<scope>"),
```

注释必须写**为什么用全路径**，否则后来者会「优化」成前缀。

### 3. 同步契约快照（不更新必红）

`backend/tests/test_openapi_contract.py` 的 `EXPECTED_OPEN_ENDPOINTS` 是冻结集合，
增删开放端点必须显式更新，否则测试失败：

```python
# 二开扩展 (app/api/<模块>.py): <说明>, scope=<scope>
"GET /api/<模块>/<端点>",
```

这个测试的作用是拦下**无意识**的开放面变更——不是障碍，是护栏。

### 4. 加权限边界断言（关键，别省）

在 `backend/tests/test_api_gateway.py::test_required_scope_mapping` 里锁死「开了什么 + 没开什么」：

```python
assert f("GET", "/api/s10/premium") == "read:market"
assert f("GET", "/api/s10/config") is None      # 管理面不得被前缀连带
assert f("POST", "/api/s10/config") is None     # 写端点必须仍关闭
```

**只断言「开了」不够**，必须同时断言「没开」。否则哪天有人把规则改成前缀，测试不会红。

### 5. 跑测试

```bash
cd backend && uv run --quiet --with pytest --with pytest-asyncio \
  python -m pytest tests/test_openapi_contract.py tests/test_api_gateway.py \
  tests/test_layering_no_service_to_api.py -q
```

### 6. 重启后实测三种状态

网关改动需重启 TSP 才生效：

```bash
launchctl kickstart -k gui/$(id -u)/com.tickflow.tsp
# 等 /health 返回 {"status":"ok"}（enriched 重算 4~10s）
# ⚠️ 必须用 /health；/api/health 不是接口，会被 SPA catch-all 接住返 200 text/html
curl -fsS http://127.0.0.1:8888/health
```

| 场景 | 期望 |
| :--- | :--- |
| 带正确 scope 的 Token | **200** |
| 带 Token 但调管理面子路径 | **403** |
| 不带 Token | **401**（`未登录或会话已过期` 不是故障） |

Token 取自 `data/user_data/api_tokens.json`（只存哈希），明文只在创建时出现一次。

### 7. 记入变更台账

`docs/secondary-development-changelog.md` 加一节：改了什么、为什么、验证结果、**回滚方式**（备份文件名 + 重启命令）。

## 常见错误

| 症状 | 原因 |
| :--- | :--- |
| 改完仍 403 | 没重启 TSP（网关是进程内规则表） |
| 测试红但不知道差什么 | 契约快照没同步；报错会列出「新增/移除」两端差异 |
| 管理面被意外放开 | 用了前缀规则 |
| Token 调用全 403 但网络通 | `API_TOKEN_LOCAL_ONLY=1` 默认只允许内网/本机 |
| 改了 `.env` 的 AI key 没生效 | 密钥真正生效的是 `data/user_data/secrets.json` |

## 边界

- **不开放**管理面：设置、数据同步、扩展表结构（建表/字段/拉取/上传）
- **不开放** SSE 流端点给裸 Token（`EventSource` 带不了 `Authorization` 头，走 `/api/events/ticket` 短期票据）
- 模拟盘交易类（`paper:trade`）**不要包进 MCP 工具**——不建议把下单交给 AI
