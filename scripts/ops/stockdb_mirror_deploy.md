# stockdb 数据镜像链路部署手册

> 2026-11-01 建成。记录 `.15 → NAS` 的数据同步架构，供换机/重建时复现。

## 架构

```
云端（数据更新 v0.3.5）
    │  按 hwid 白名单放行，只有 .15 能拉
    ▼
.15 (10.10.10.15, Windows)  采集端
    ├─ D:\stockdb\data, data1      LevelDB 分片
    ├─ stockdb_http.py :8000       HTTP 镜像（只读，常开）
    └─ stockdb-daily-update       每日 16:20 更新 + 生成 manifest + 写 ready
         │
         │  内网 HTTP（146 MB/s）
         ▼
NAS (10.10.10.10, Linux)    读服务端
    ├─ stockdb.service :7899       TSP 唯一读源
    ├─ stockdb-watch.service       常驻：ready 指纹变了才同步，未变 no-op
    ├─ snapshot/current.json       每表水位 + 原子发布指针
    └─ lgdb-tsp-bridge :3021       → 127.0.0.1:7899
```

**为什么这样分**：`.15` 是 Windows，依赖 `TdxW.exe`（通达信终端，无 Linux 版），只能留在 Windows。
但 Windows 的 stockdb 会崩、会因更新停服，所以读服务放 NAS（Linux，systemd 守护）。

## 关键设计

### 1. ready 信号驱动，不猜时间（D12）
`.15` 每日流程跑完（下载 + 生成 manifest）后才写 `sync_ready.json`。
NAS 侧的 `stockdb_watch.py` 常驻轮询它，而不是按固定时间同步——实测下载耗时
20 分钟到 2 小时波动，无法预估。

```json
{"ts": 1793501683, "iso": "2026-11-01 10:54:43"}
```

NAS 比对的是 `manifest_sha256`：
- 与 `snapshot/last_seen.json` 相同 → **no-op**；
- 与 `snapshot/current.json` 的 `source_manifest_sha256` 相同 → 只更新 last_seen；
- 出现新指纹 → 触发一次 `nas_daily_sync.sh`。

不再有“今天必须 ready，否则 6 小时超时”的语义。

### 1b. 每表水位 + 原子发布（D11/D13）
`manifest.txt` 是文件级清单，没有表语义。同步完成后 `table_watermark.py` 查
`stockdb.service:7899` 自算每表：

```json
{"table":"日k","rows":20019761,"max_date":"2026-11-06",
 "sha256":"…","sha256_scope":"watermark","published_at":"…"}
```

整份水位算 `snapshot_id`，先写 `snapshot/staging/<id>.json`，校验通过后
`os.replace` 成 `snapshot/current.json`。失败只写 `snapshot/stale.json`，
旧 current 保留；`--rollback <snapshot_id>` 可从 `snapshot/history/` 切回。

分钟表全量 `len` 很慢（实测 >180s），默认 1800s；超时写
`rows=null + rows_status=timeout`，不伪造行数。

### 1c. 双跑对账（D14）
`compare_read_model.py` 比较已发布水位与实时 stockdb，写
`snapshot/compare/latest.json`。TSP 侧 `/api/data/read-model` 展示结果；
只有 `TSP_READ_MODEL_MODE=on` 且配置了兼容端点时才切行情 URL，回滚改回 `off`。

### 2. 停服才是必须的
LevelDB 运行时对 9 个文件持有 Windows 独占锁：
`data/` 与 `data1/` 各 3 个 `LOCK` / `MANIFEST-*` / `*.log`。
**不停服读不到这些文件**（HTTP 返回 404，Python 抛 `PermissionError`）。

### 3. CURRENT 必须同步
`.15` 每次重启 stockdb，LevelDB 会把 `CURRENT` 指向新的 `MANIFEST-*`。
如果 NAS 的 `CURRENT` 指着 `.15` 已经不用的 MANIFEST，**数据库会打开成空库**（不报错，静默返回 0 条）。
所以同步后必须把 `.15` 的 `CURRENT` 覆盖过去。

### 4. manifest.txt 不是 LevelDB 的 MANIFEST
- LevelDB `MANIFEST-xxxxxx`：二进制，数据库内部结构，stockdb 自己读
- 我们的 `manifest.txt`：纯文本 `<sha256> <size> <rel-path>`，同步脚本读

后者是跨机复制需要的「快递清单」：知道该下哪些文件、传对不对、哪些该删。

## 部署步骤

### `.15` 侧

```powershell
# 1. HTTP 镜像（常开，是 NAS 的唯一数据通道）
#    C:\Users\administrator\stockdb_http.py  端口 8000，root=D:\stockdb
#    启动器 run_http_mirror.bat 本仓有副本，部署时覆盖过去
schtasks /create /tn "stockdb-http-mirror" /tr "C:\Users\administrator\run_http_mirror.bat" `
  /sc onstart /ru SYSTEM /rl HIGHEST /f

# 1b. 镜像看门狗（每 5 分钟幂等检查一次，补 onstart 任务被杀后不自愈的洞）
#     2026-11-07 事故：Task Scheduler 默认 ExecutionTimeLimit=PT72H，开机触发
#     的 onstart 任务在 +72h 被终止（11-03 18:39:39 → 11-06 18:39:39），
#     8000 静默停摆到次日 10:25，且没有任何告警。
#     ⚠️ 两个镜像任务都必须显式设 PT0S（不限时），否则 72h 后必被杀。
#     脚本本身把 python 放后台，每 10s 探一次 /health；进程消失或连续 3 次
#     健康检查失败就重启。看门狗任务因此在有镜像时长期处于 Running（后续
#     5 分钟触发被 Task Scheduler 跳过），这是设计内的单实例保护；
#     LastTaskResult=0x800710E0 即「任务仍在运行」，不是失败。
schtasks /create /tn "stockdb-http-watchdog" /tr "C:\Users\administrator\run_http_mirror.bat" `
  /sc minute /mo 5 /ru SYSTEM /rl HIGHEST /f

# 1c. 去掉默认 72h 执行时限（schtasks 不支持，必须用 PowerShell）
powershell -NoProfile -Command "foreach ($n in 'stockdb-http-mirror','stockdb-http-watchdog') { $s=(Get-ScheduledTask -TaskName $n).Settings; $s.ExecutionTimeLimit='PT0S'; Set-ScheduledTask -TaskName $n -Settings $s }"

# 2. 每日数据更新（交易日闸门 → 编排器 → manifest → ready），带守护重试
#    入口是 _daily_sync_loop.py 而不是 .bat：失败会每 30 分钟重试，
#    直到 ready 反映今天或越过次日 09:00 的绝对截止
schtasks /create /tn "stockdb-daily-update" /tr "D:\stockdb\_run_daily_loop.bat" `
  /sc daily /st 16:20 /ru SYSTEM /rl HIGHEST /f

# 3. 同步观测探针（只读采样，每 30 分钟）—— 回答「盘中有没有增量」
schtasks /create /tn "stockdb-sync-probe" /tr "D:\stockdb\_run_probe.bat" `
  /sc minute /mo 30 /ru SYSTEM /rl HIGHEST /f

# 4. 7899 不再需要（读服务已迁 NAS）
schtasks /change /tn "stockdb-service" /disable
```

**三个脚本的分工**（仓库里都在 `scripts/ops/stockdb_mirror/`）：

| 文件 | 部署到 `.15` | 作用 |
| :--- | :--- | :--- |
| `sync_gate.py` | `D:\stockdb\sync_gate.py` | 交易日闸门 + 只读探针，三模式共用 |
| `daily_sync.bat` | `D:\stockdb\_daily_sync.bat` | 跑一轮完整流程 |
| `daily_sync_loop.py` | `D:\stockdb\_daily_sync_loop.py` | 守护重试，直到今天有 ready |
| `make_ready.py` | `C:\Users\administrator\make_ready.py` | **按 manifest 指纹**决定写不写 ready |
| `run_http_mirror.bat` | `C:\Users\administrator\run_http_mirror.bat` | 镜像监督器：幂等（`/health` 已 ok 就退出）+ 清理僵死进程 + 后台拉起 + 每 10s 探活、连续 3 次失败重启 |
| `genman.py` | `C:\Users\administrator\genman2.py` | manifest 生成；必须 `tmp + os.replace` 原子写，避免 NAS 读到半截清单 |

NAS 侧新增：

| 文件 | 部署到 | 作用 |
| :--- | :--- | :--- |
| `table_watermark.py` | `/vol1/1000/appdata/stockdb/` | 每表水位采集 + staging/校验/原子发布 `current.json` |
| `compare_read_model.py` | 同上 | 快照水位 vs 实时 stockdb 双跑对账 |
| `stockdb_watch.py` | 同上 | 常驻 watcher：ready 指纹变化才同步 |
| `nas_daily_sync.sh` | 同上 | 单次同步 + CURRENT 修复 + 水位发布 |
| `stockdb-watch.service` | `/etc/systemd/system/` | watcher 的 systemd 单元 |

**`make_ready.py` 的指纹校验不能省。** 原版无条件写 ready，而编排器
rc=0 也包含「重试 6 次后放弃、零字节增长」这种情况 —— 照写就会让 NAS
同步一次，用旧数据覆盖掉好的数据。现在只有 manifest 的 sha256 变了才写。

**`stockdb_sync_v5.py` 的改动**（`D:\stockdb\stockdb_sync_v5.py.bak-20261101-0055` 是原版）：
```python
# 默认 0 = 同步结束后不启动 stockdb；设 STOCKDB_AUTOSTART=1 恢复旧行为
AUTOSTART_STOCKDB = os.environ.get("STOCKDB_AUTOSTART", "0") == "1"
...
if stockdb_stopped and AUTOSTART_STOCKDB:
    start_stockdb()
elif stockdb_stopped:
    log("stockdb NOT restarted (AUTOSTART_STOCKDB=0; read service is on NAS)")
```

`sync_url.txt` 映射规则：**非注释行按行序对应 `data`/`data1`/`data2`，不能删行只能注释**。

### NAS 侧

```bash
systemctl enable --now stockdb.service       # 7899 读服务
systemctl disable --now stockdb-sync.timer   # 旧的固定时刻触发（已由 watcher 取代）
systemctl enable --now stockdb-watch.service # 常驻 watcher
```

`stockdb.service` 要点：`Restart=always`、`OOMScoreAdjust=-500`（曾因 OOM 被杀）。

手工验证：

```bash
cd /vol1/1000/appdata/stockdb
python3 table_watermark.py --base snapshot --publish --source-manifest-sha <sha>
python3 compare_read_model.py --base snapshot
python3 table_watermark.py --base snapshot --rollback <snapshot_id>
```

## 维护

**日常**：全自动，无需干预。

**排查**：
```bash
tail -30 /vol1/1000/appdata/stockdb/nas_daily_sync.log   # NAS 同步日志
tail -30 /vol1/1000/appdata/stockdb/stockdb_watch.log    # watcher 触发/no-op 日志
cat /vol1/1000/appdata/stockdb/snapshot/current.json     # 已发布每表水位
cat /vol1/1000/appdata/stockdb/snapshot/compare/latest.json  # 最近双跑对账
cat /vol1/1000/appdata/stockdb/snapshot/stale.json       # 存在即发布失败/未恢复
tail -20 /vol1/1000/appdata/stockdb/stockdb_sync.log     # .15 下载日志
ssh win10ltsc "type D:\stockdb\_http_watchdog.log"       # 镜像启停记录（.15）
curl -s http://10.10.10.15:8000/health                   # 镜像判活，应返回 status=ok
```

**手动触发一次完整同步**：
```bash
ssh fnos "systemctl stop stockdb-watch.service && bash /vol1/1000/appdata/stockdb/nas_daily_sync.sh; systemctl start stockdb-watch.service"
```

**回滚到 `.15` 直接读**（NAS 出问题时）：
```bash
ssh fnos "rm /etc/systemd/system/lgdb-tsp-bridge.service.d/20-lgdb-local.conf \
  && systemctl daemon-reload && systemctl restart lgdb-tsp-bridge"
# ⚠️ .15 的 stockdb-service 任务与 7899 读服务已在 2026-11-01 下线（实测不存在），
#    此回滚路径不可用；NAS 读服务故障时只能修复 NAS，不能切回 .15。
```

## 已知限制

1. **NAS 同步期间停服约 12 秒**（单份数据，无法 A/B 热切换）。NAS 只剩 37 GB，装不下两份 25 GB。
2. **数据仍是单份**，NAS 磁盘故障会丢。
3. **NAS 上 `tsp-data-report.service` 是失效的历史残留**（指向已迁走的 `/vol1/1000/appdata/tsp/`），
   报告已改由 Mac 的 `com.tickflow.tsp.datareport` 承担，该 unit 可删除。
