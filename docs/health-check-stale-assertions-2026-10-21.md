# 体检脚本 `system_health_check.py` 过期断言诊断报告

- 日期：2026-10-21
- 触发背景：P0 修复 `~/.hermes/scripts/system_health_check.sh` 指向已删目录后，脚本能跑通但仍有 3 项失败
- 当前状态：**23/26 通过**（修复前 16/26），LGDB 相关 5 项全部 ✅
- 本报告**不含代码改动**（按用户决定：过期断言先不改，只出诊断）

---

## 一、剩余 3 项失败明细

| # | 断言名 | 报错 | 性质 |
|---|--------|------|------|
| 1 | `DB: SQLite文件存在` | `找不到 /Users/admin/projects/data/trading_data.db` | 过期假设：断言一个已废弃的存储层 |
| 2 | `语法: weekly_vacuum.py` | `weekly_vacuum.py 不存在` | 过期假设：脚本已归档，但检查清单未同步 |
| 3 | `系统: DB文件大小` | `FileNotFoundError: [Errno 2] ... trading_data.db` | 过期假设：与 #1 同源 |

> 注：Hermes 上下文中另有一项 `系统: crontab 或 hermes cron 任务存在` 曾报
> `FileNotFoundError: [Errno 2] No such file or directory: 'hermes'`。
> 该项在换用 Apple 签名 venv 后**已自动转 ✅**（PATH 能找到 hermes），
> 且断言逻辑本身在 Apple venv 下依然成立——Hermes cron 里没有竞价任务，
> 真正持有竞价任务的是 APScheduler 的 `tb_opening_call`（9:30）。
> **该项不需修改**，因为它当前判定为通过；但其判定依据与实际调度归属不一致，
> 详见下文第三节「潜在风险」。

---

## 二、逐项成因与建议改法

### #1 + #3：死 SQLite 路径（2 项）

**现状**

```
settings.DB_PATH = /Users/admin/projects/data/trading_data.db   → 不存在
实际文件：/Users/admin/.Trash/data/trading_data.db               → 0 字节，8-12 已挪进回收站
~/projects/data/                                                  → 整个目录已不存在
```

**成因**：老 S8 体系是 SQLite（`v_user_holdings` / `v_user_trades` / `daily_kline` 等），
8-12 起迁移到 **parquet + LGDB**。`config.py` 的 `DB_PATH` 默认值仍指向旧路径，
可由 `TRADING_DB_PATH` 覆盖，但没有任何地方设置它。

**建议改法（未实施）**：把这两项改为检查**现役**存储层，而非删除——
- `DB: SQLite文件存在` → 改为校验 parquet 根目录 + 关键分区存在
- `系统: DB文件大小` → 改为统计现役存储规模（parquet 目录总量 / LGDB 表容量）

**不建议**：直接删掉这两项。删掉会失去"存储层整体可读性"的兜底检查，
而体检脚本的价值正在于覆盖全链路。改为校验现役存储是等价强度的做法。

### #2：`weekly_vacuum.py` 语法检查

**现状**

```
检查清单：scripts/trading/scripts/system_health_check.py:106  SCRIPTS_TO_CHECK 含 'weekly_vacuum.py'
实际位置：scripts/trading/scripts/.archive/weekly_vacuum.py   （2026-10-20 归档，红线1：不物理删除）
```

**成因**：2026-10-20 按任务矩阵 A16 归档 `weekly_vacuum.py`（每周 SQLite VACUUM），
归档时更新了任务矩阵，但**没有同步体检脚本的 `SCRIPTS_TO_CHECK` 清单**。
这是一处典型的"归档漏改调用点"——正是红线 2 所指的风险类型。

**建议改法（未实施）**：从 `SCRIPTS_TO_CHECK` 移除 `'weekly_vacuum.py'`。
脚本本体保留在 `.archive/`，符合红线 1（归档不物理删除、保留可查询）。

**顺带发现**：`weekly_vacuum.py` 的 VACUUM 目标是
`~/projects/data/trading_data.db`——即上面那个 0 字节的废库。
即该脚本即使不归档也**必然失败**（`getsize` 抛 FileNotFoundError，0 字节还会除零）。
所以移除检查项不损失任何实际保护。

---

## 三、潜在风险（本次不改，但需记录）

### 3.1 `系统: crontab 或 hermes cron 任务存在` 的判定依据已过时

```python
r = subprocess.run(['hermes', 'cron', 'list'], ...)
assert '09:30' in r.stdout or 'opening' in r.stdout.lower() or '竞价' in r.stdout
```

**当前事实**：

| 调度器 | 竞价任务 | 备注 |
|--------|---------|------|
| Hermes cron（8 个 job） | ❌ 无 | 治理后只剩 5 启用 / 3 暂停，均非竞价 |
| TSP APScheduler | ✅ `tb_opening_call`（mon-fri 9:30 → `opening_call_report.py`） | 2026-10-20 定稿：APScheduler 管业务任务，Hermes cron 只管跨进程运维监控 |

该断言之所以现在能通过，是因为 `hermes cron list` 的输出里恰好含有 `09:30`——
来自 `61389f525628`（`*/30 9-18 * * 1-5` cron失败检测重发watchdog）的调度串，
**与竞价任务无关**。也就是说这是一次**巧合通过**，不是真实校验。

**风险**：一旦该 watchdog job 的调度被调整（例如挪到非 9-18 时段），本项会转为失败；
反之，若 Hermes cron 里碰巧出现含 `opening` 字样的任务名，会误判为通过。

**建议改法（未实施）**：改为校验 APScheduler 侧的任务注册，例如读
`backend/app/jobs/trading_scripts.py` 的 job 列表或访问后端 API
`/api/jobs` 确认 `tb_opening_call` 存在，与实际调度归属对齐。

### 3.2 `config.py` 的 `DB_PATH` 默认值仍指向废路径

`config.py:18-21` 的 `DB_PATH` 默认 `~/projects/data/trading_data.db`。
除体检脚本外，还有 10 个脚本硬编码或引用同一路径：

```
scripts/trading/scripts/backfill_minute_klines.py:18
scripts/trading/scripts/m3_live_signal.py:18,97
scripts/trading/scripts/s8_stop_monitor.py:35
scripts/trading/scripts/backfill_etf_eastmoney.py:15
scripts/trading/scripts/daily_review.py:45        （还是 Linux 路径 /home/admin/...）
scripts/trading/scripts/review_schema.py:6
scripts/trading/scripts/restore_local_review_data.py:6
scripts/trading/scripts/backtest_oil.py:14
scripts/trading/hermes_scripts/collect_etf_kline.sh:46
scripts/trading/scripts/pull_lof_data.sh:19      （用 TSP_HOME 拼接）
```

这些脚本若被调度到，会以 `FileNotFoundError` 失败。当前 APScheduler 的 24 件业务任务
里**没有**引用它们，故不影响在跑的任务；但属于潜在雷区，
建议后续统一梳理（可归入交接文档第 3 节的后续待办）。

---

## 四、本次 P0 修复涉及的全部改动

| 位置 | 改动 | 说明 |
|------|------|------|
| `~/.hermes/scripts/system_health_check.sh` | exec 指向改为仓库真身 + `TSP_HOME` 导出 | P0 主修复；备份 `.bak-20261021` |
| `scripts/trading/scripts/system_health_check.sh` | 优先用 `.venv-apple`，回退 `.venv` | 见下节 |
| `scripts/trading/scripts/system_health_check.py` | 「资金流水」表移出必需表清单，降级 WARN | 用户拍板项 |
| `scripts/trading/.venv-apple/`（新建，gitignored） | 基于 `/usr/bin/python3` 的 venv | 保留 Apple 签名 |

### 为什么需要 `.venv-apple`

**机制**：macOS 15 本地网络隐私（Apple TN3179）按**代码签名身份**分档放行，
ad-hoc 签名与无签名的第三方二进制因无稳定身份而被静默拒绝（表现为 `Errno 65` EHOSTUNREACH，
非权限错误）。判定同时受**责任链**影响——Apple 官方说明「从终端启动的命令行工具及其
子进程豁免」，而 GUI 应用派生的进程链不豁免。

> ⚠️ 早期表述「Apple 签名二进制即可豁免」不够精确。经后续对照实验修正：
> **Developer ID 签名同样会被拦**（官方 python3.13 有 `TeamID=BMM5U3QVKW` + Apple 公证链，
> 在 Hermes 上下文仍 `Errno 65`）；豁免还取决于启动上下文。
> 完整实测矩阵与机制说明见 **`docs/macos-local-network-privacy-2026-10-21.md`**。

**实测证据**（同一台机、同一目标 `10.10.10.15:7899`）：

| 上下文 | venv python（uv 装，adhoc 签名） | Apple 签名二进制（`/usr/bin/curl`、`/usr/bin/python3`） |
|--------|-------------------------------|---------------------------------------------|
| launchd（`launchctl submit`） | ✅ TCP OK 0.001s | ✅ |
| Hermes gateway（`hermes cron run`） | ❌ `[Errno 65] No route to host` | ✅ |
| WorkBuddy shell | ❌ `[Errno 65] No route to host` | ✅ |

签名对照：

```
/Library/Developer/CommandLineTools/.../python3.9   Identifier=com.apple.python3   TeamIdentifier=59GAB85EFG
/Users/admin/projects/tsp/scripts/trading/.venv/bin/python    Signature=adhoc  TeamIdentifier=not set
/Users/admin/.hermes/tools/python-3.14.7-.../bin/python3      Signature=adhoc  TeamIdentifier=not set
```

**排除项**（均已实测证伪）：
- 不是沙箱拦截（`dangerouslyDisableSandbox=true` 复测仍 Errno 65）
- 不是代理问题（`urllib.request.getproxies()` / `scutil --proxy` 均无代理；
  显式设 `http_proxy=10.10.10.253:1080` 与 `127.0.0.1:7899` 均无效）
- 不是路由问题（`10.10.10/24` 在 en0，`.15` 有 ARP 项，`/usr/bin/nc` 直连 OK）
- 不是 LGDB 服务故障（`len 每日板块`=360，耗时 0.013s；`len 日k`=19913472，20.9s 属大表正常）
- 不是环境变量问题（Hermes 的 `build_subprocess_env` 只做密钥清洗，不涉网络策略）

**解法**：`.venv-apple` 用 `/usr/bin/python3 -m venv` 建立，
其 `bin/python3` 真实路径仍是
`/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3.9`
（保留 `Identifier=com.apple.python3`），故在受限上下文中 LGDB 连通性恢复。

**依赖**（Python 3.9 实测足够）：
`requests` 2.32.5、`beautifulsoup4` 4.15.0、`urllib3<2`（避开 LibreSSL 的 NotOpenSSLWarning）
—— 体检脚本依赖链 `system_health_check → lgdb_reader → lgdb_client → requests`、
`trading_common → bs4/proxy_utils/retry_utils` 全部可满足；
经扫描相关模块**无 3.10+ 语法**（无 PEP604 `|` 联合类型、无 `match`）。

**验证结果**（Hermes 上下文，2026-10-21 09:17:37）：
LGDB 5 项全部 ✅，`系统: 数据新鲜度` ✅，`系统: crontab 或 hermes cron 任务存在` ✅，
总计 **23/26 通过**（修复前 16/26）。

---

## 五、遗留待办

1. 剩余 3 项过期断言待用户决策后统一修改（死 sqlite ×2、weekly_vacuum.py ×1）
2. `系统: crontab 或 hermes cron 任务存在` 改为校验 APScheduler `tb_opening_call`（见 3.1）
3. `config.py` 的 `DB_PATH` 默认值与 10 个引用废路径的脚本待梳理（见 3.2）
4. `.venv-apple` 需要重建脚本（当前仅手工建立，未入库）；建议加 `scripts/trading/.venv-apple/` 构建说明
5. 交接文档第 3 节其余待办：P1 `reprobe_capabilities` 守卫、P2 新闻链 10→3、
   P3 三条暂停 job 路径、P4 `daily_board_review_v6.py` 跑两次、P5 `memory_audit.py` 体检复核
