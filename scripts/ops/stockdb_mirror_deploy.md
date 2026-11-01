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
    ├─ stockdb-sync.timer          16:10 触发，轮询 ready 后同步
    └─ lgdb-tsp-bridge :3021       → 127.0.0.1:7899
```

**为什么这样分**：`.15` 是 Windows，依赖 `TdxW.exe`（通达信终端，无 Linux 版），只能留在 Windows。
但 Windows 的 stockdb 会崩、会因更新停服，所以读服务放 NAS（Linux，systemd 守护）。

## 关键设计

### 1. ready 信号驱动，不猜时间
`.15` 每日流程跑完（下载 + 生成 manifest）后才写 `sync_ready.json`。
NAS 侧轮询它，而不是按固定时间同步——实测下载耗时 20 分钟到 2 小时波动，无法预估。

```json
{"ts": 1793501683, "iso": "2026-11-01 10:54:43"}
```

NAS 比对的是**日期**，昨天的标记不会触发今天的同步。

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
schtasks /create /tn "stockdb-http-mirror" /tr "C:\Users\administrator\run_http_mirror.bat" `
  /sc onstart /ru SYSTEM /rl HIGHEST /f

# 2. 每日数据更新（编排器 + manifest + ready）
schtasks /create /tn "stockdb-daily-update" /tr "D:\stockdb\_daily_sync.bat" `
  /sc daily /st 16:20 /ru SYSTEM /rl HIGHEST /f

# 3. 7899 不再需要（读服务已迁 NAS）
schtasks /change /tn "stockdb-service" /disable
```

`_daily_sync.bat`：
```bat
@echo off
cd /d D:\stockdb
set PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe
"%PY%" D:\stockdb\stockdb_sync_v5.py
if errorlevel 1 goto :fail
"%PY%" C:\Users\administrator\genman2.py >> D:\stockdb\_genman.log 2>&1
if errorlevel 1 goto :fail
"%PY%" C:\Users\administrator\make_ready.py
exit /b 0
:fail
exit /b 1
```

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
systemctl enable --now stockdb-sync.timer    # 16:10 触发同步
```

`stockdb.service` 要点：`Restart=always`、`OOMScoreAdjust=-500`（曾因 OOM 被杀）。

## 维护

**日常**：全自动，无需干预。

**排查**：
```bash
tail -30 /vol1/1000/appdata/stockdb/nas_daily_sync.log   # NAS 同步日志
tail -20 /vol1/1000/appdata/stockdb/stockdb_sync.log     # .15 下载日志
```

**手动触发一次完整同步**：
```bash
ssh fnos "systemctl start stockdb-sync.service"
```

**回滚到 `.15` 直接读**（NAS 出问题时）：
```bash
ssh fnos "rm /etc/systemd/system/lgdb-tsp-bridge.service.d/20-lgdb-local.conf \
  && systemctl daemon-reload && systemctl restart lgdb-tsp-bridge"
# 然后把 .15 的 7899 重新启用：schtasks /change /tn "stockdb-service" /enable && schtasks /run /tn "stockdb-service"
```

## 已知限制

1. **NAS 同步期间停服约 12 秒**（单份数据，无法 A/B 热切换）。NAS 只剩 37 GB，装不下两份 25 GB。
2. **数据仍是单份**，NAS 磁盘故障会丢。
3. **NAS 上 `tsp-data-report.service` 是失效的历史残留**（指向已迁走的 `/vol1/1000/appdata/tsp/`），
   报告已改由 Mac 的 `com.tickflow.tsp.datareport` 承担，该 unit 可删除。
