# 日志轮转（tsp-stderr.log / tsp-stdout.log）

> 2026-11-01 · 起因：`data/tsp-stderr.log` 涨到 **821MB**、`tsp-stdout.log` 7.4MB，
> 且 95% 以上是 httpx 的逐请求 INFO 行（已由 `app/main.py` 的 `LOG_HTTPX_DEBUG`
> 开关收敛，见下）。文件没有轮转，排查时 `grep` 扫它会卡死几分钟。

## 一、为什么必须先 truncate，不能 mv / rm

这是整套方案的核心，违反它日志会"凭空消失"。

这两个文件不是脚本自己 `open()` 的，而是 **launchd 把 uvicorn 的 stdout/stderr
重定向过去的**。进程启动时拿到的是那个 inode 的文件描述符（fd），之后一直往
这个 fd 写，**它认的是 inode，不是路径**。

| 操作 | 后果 |
|---|---|
| `mv tsp-stderr.log old.log` | 新文件占住路径，但进程 fd 仍指向旧 inode → 后续日志全部写进 `old.log`，新文件永远 0 字节。表现为"日志没了"。 |
| `rm tsp-stderr.log` | 同上，变成匿名 inode；空间还被占着，直到进程退出才释放。 |
| `truncate -s 0 tsp-stderr.log` ✅ | **就地**把同一个 inode 长度截为 0。fd 依然有效，下次写入从偏移 0 开始；路径不变、inode 不变、进程无感、不重开文件。 |

这正是 logrotate 的 `copytruncate` 模式：**先把内容复制走，再就地清空**。
`scripts/ops/rotate_logs.sh` 的执行顺序是：

```
tail -n 20000 <file> | gzip -c > data/archive/<name>-<ts>.log.gz  # 1. 先归档
truncate -s 0 <file>                                              # 2. 再清空
```

顺序不能反。脚本里若 gzip 失败或归档为空，会**保留原文件不动**并 `rc=1`
（宁可日志大，不可日志丢）。

## 二、归档尾部行数与阈值的取舍

**2026-11-04 调整：`MAX_MB` 100 → 512、`TAIL_LINES` 2000 → 20000。** 起因是
11-01 那次轮转前日志已涨到 783MB，而只留尾部 2000 行意味着几个小时的排障记录
就被清掉——11-03 查「新闻少跑两轮」时，相关行已经不在了。按最坏 100MB/天估算
512MB 够 5 天，仍远低于磁盘水位。

原取值（100MB / 2000 行）的理由是：

- 排障看的是"刚才发生了什么"，最近 2000 行足够；
- 800MB 全文 gzip 也要几分钟 + 上百 MB 归档，性价比低。

这条对**首次 821MB 存量**依然成立；日常增量日志用不上这么大的保留量级。

**首次轮转已于 2026-11-01 执行过，用的是取证模式**：821MB 整份 gzip 成
`data/archive/tsp-stderr.log-20261101-112911.log.gz`（42MB），原文件就地清空、
inode 未变。所以现在再跑只会走"未超阈值→跳过"。

后续若又有大文件要留全文，先跑一次：

```bash
PRESERVE_FULL=1 bash scripts/ops/rotate_logs.sh   # 整份 gzip 归档后再清空
```

归档落在 `data/archive/`，每个源文件保留最近 7 份（`KEEP=7`）。

## 三、手工操作

```bash
# 1) 先看会做什么（不动任何文件）
DRY_RUN=1 bash scripts/ops/rotate_logs.sh

# 2) 真跑一次
bash scripts/ops/rotate_logs.sh

# 3) 完整取证模式（大文件慢，需几分钟）
PRESERVE_FULL=1 bash scripts/ops/rotate_logs.sh

# 4) 调阈值/保留份数（都是环境变量，不用改脚本）
MAX_MB=50 TAIL_LINES=5000 KEEP=14 bash scripts/ops/rotate_logs.sh
```

可用环境变量：

| 变量 | 默认 | 含义 |
|---|---|---|
| `TSP_REPO` | `/Users/admin/projects/tsp` | 仓库根 |
| `MAX_MB` | `512` | 超过多少 MB 才轮转 |
| `TAIL_LINES` | `20000` | 归档末尾多少行 |
| `KEEP` | `7` | 每个源文件保留几份归档 |
| `DRY_RUN` | `0` | `1` = 只打印，不动文件 |
| `PRESERVE_FULL` | `0` | `1` = 整份归档（取证用） |

## 四、定时触发：实际走 Hermes cron（launchd 在本机不可用）

### 4.1 现状（2026-11-01 落地）

轮转由 **Hermes cron** 每天 06:10 触发：

| 项 | 值 |
|---|---|
| job id | `e3a5353b069b` |
| 名称 | `TSP 日志轮转（每日06:10）` |
| cron | `10 6 * * *` |
| 模式 | `no-agent`（脚本 stdout 原样投递，**空 stdout = 静默**） |
| 脚本 | `~/.hermes/scripts/tsp_rotate_logs.sh`（包装器，转调本仓库 `scripts/ops/rotate_logs.sh`） |
| 投递 | `wecom:woJjdZUAAANWp5DaiX0wagxHoPPngQGA`（与系统健康检查同通道） |

查看与调整：

```bash
~/.local/bin/hermes cron list                      # 看 next run / last status
~/.local/bin/hermes cron runs e3a5353b069b         # 看执行历史
~/.local/bin/hermes cron run e3a5353b069b          # 让它在下一次 tick 立刻跑一次
~/.local/bin/hermes cron edit e3a5353b069b ...     # 改时间
~/.local/bin/hermes cron remove e3a5353b069b       # 删除
```

包装器特意做了**静音**：`rotate_logs.sh` 每次都会打印"跳过(未超 512MB)"，
全量透出就变成每天一条噪音。包装器的规则是——只有真轮转了（出现
`已就地清空`）或出错了（出现 `!!` / `rc≠0`）才输出。

为什么不直接让 hermes 调仓库里的脚本？`--script` 只接受
`~/.hermes/scripts/` 下的路径，所以中间必须有一层包装器。

### 4.2 为什么不是 LaunchAgent（原始设计已废弃）

原设计是用户级 LaunchAgent `com.tsp.rotate-logs`，`install-log-rotation.sh`
能正确生成 plist（`plutil -lint` 通过），但 **`launchctl bootstrap` 一律失败**：

```
$ launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.tsp.rotate-logs.plist
Bootstrap failed: 5: Input/output error
```

已排除 plist 内容问题 —— 连一个只有 `Label` + `/bin/echo` 的最小 plist 放在
`/tmp` 下也报同样的错；而**已有的** agent（`com.tickflow.tsp` 等）用
`launchctl kickstart` 完全正常，`launchctl enable` 也返回 0。差别在文件属性上：

```
$ xattr ~/Library/LaunchAgents/com.tickflow.tsp.datareport.plist   # 已工作的那个
（空）
$ xattr ~/Library/LaunchAgents/com.tsp.rotate-logs.plist            # 新建的
com.apple.provenance
```

本机所有由沙箱内进程写出的文件（`echo x > f`、`cp`、Write 工具，连 `/tmp`
下都一样）都会被冠上 `com.apple.provenance`，而该属性 **`xattr -d` 返回 0
却删不掉**（`xattr -c` 同理），疑似内核/沙箱侧受保护属性。launchd 拒绝加载
这类 plist。

> 结论：这是环境限制，不是脚本 bug。若将来该限制解除（换机、升级、或拿到
> 有权限的 shell），`bash scripts/ops/install-log-rotation.sh` 仍可用，它会
> 生成 plist 并 bootstrap —— **但现在它会先校验 `launchctl print` 通过才报
> 成功**，装不上会直接 die 并提示用 Hermes cron。
> 届时记得先 `hermes cron remove e3a5353b069b`，否则两处都在轮转（脚本幂等，
> 不会坏数据，只是重复）。

### 4.3 plist 的设计要点（保留备查）

- Label：`com.tsp.rotate-logs`；时点 **每天 06:10**（`StartCalendarInterval`）。
  选这个点是因为盘后任务（19:00 管道 / 22:21 新闻采集 / 22:30 聚合）和凌晨备份
  都已完成、白班还没开始，此刻清空不会截断任何进行中的排障。Hermes cron 沿用同一时点。
- `RunAtLoad = false`：登录时不立刻跑，避免和手工触发叠加。
- plist 里 `PATH` 显式写 `/usr/bin:/bin:/usr/sbin:/sbin`（launchd 默认 PATH 很窄，
  `gzip`/`truncate` 都在这几个目录里）。
- launchd 输出落 `data/logs/rotate_logs.launchd.log`。

## 五、卸载

Hermes cron（当前形态）：

```bash
~/.local/bin/hermes cron remove e3a5353b069b
rm -f ~/.hermes/scripts/tsp_rotate_logs.sh
```

LaunchAgent（若将来启用过）：

```bash
bash scripts/ops/install-log-rotation.sh --uninstall
```

两者都**不会**删除 `data/archive/` 下已生成的归档，需要的话手工清理：

```bash
du -sh data/archive/          # 先看占多少
rm -rf data/archive/          # 确认后再删
```

## 六、配套：先砍掉日志源头

轮转只是兜底。日志暴涨的根因是 **httpx 逐请求 INFO**（gtimg 分钟K 是逐只请求，
一轮几千行）。`backend/app/main.py` 已在 `logging.basicConfig(...)` 之后加了：

```python
if not os.environ.get("LOG_HTTPX_DEBUG"):
    for _noisy in ("httpx", "httpcore"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)
```

生效后 `httpx`/`httpcore` 的 INFO 不再落盘。临时需要看 HTTP 细节时：

```bash
LOG_HTTPX_DEBUG=1 <启动命令>     # 恢复逐请求日志
```

注意这是模块级的设置，改环境变量需要**重启服务**才生效。

## 七、验收清单

```bash
# 1. 语法（不执行）
bash -n scripts/ops/rotate_logs.sh
bash -n scripts/ops/install-log-rotation.sh
bash -n ~/.hermes/scripts/tsp_rotate_logs.sh

# 2. 干跑，确认判定逻辑（不动文件）
DRY_RUN=1 bash scripts/ops/rotate_logs.sh

# 3. 真跑后确认：原文件变小、inode 未变、归档存在
ls -li data/tsp-stderr.log data/archive/

# 4. 确认进程 fd 仍指向同一文件（copytruncate 的关键证据）
lsof -p $(launchctl print gui/$(id -u)/com.tickflow.tsp | grep -m1 "pid = " | tr -dc '0-9') \
  | grep -E "tsp-(stderr|stdout)\.log"

# 5. 定时任务在位
~/.local/bin/hermes cron list | grep -A4 e3a5353b069b
```

**2026-11-01 首次轮转实测**：

```
轮转前  inode=20689936 size=821240201
归档整份(取证模式): tsp-stderr.log 783MB → data/archive/tsp-stderr.log-20261101-112911.log.gz
已就地清空(保留 inode): tsp-stderr.log, 归档 44410456 字节
轮转后  inode=20689936 size=0          ← inode 未变
tsp-stdout.log 7MB → 跳过(未超 100MB)
```

重启后新 stderr 是 `size=14997 blocks=32`（16K），**没有出现稀疏大洞** ——
说明转向 0 之后是从头开始写的正常文件。

> 注意：truncate 后若进程 fd 的写偏移仍停在旧位置，下一次写会造出一个
> 表面体积等于旧大小、实际几乎不占盘的**稀疏文件**。本机实测未出现；万一
> 出现（`du` 远小于 `ls -l`），重启一次服务即可，且不影响日志内容完整性。
