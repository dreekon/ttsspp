# macOS 15 本地网络隐私：判定机制与实测矩阵

> 2026-10-21 · 起因：TSP 换机后 Hermes job `7c8efa44a453`（系统健康检查）连败 13 次，
> 修好 wrapper 后仍 10 项失败，其中 5 项源于 venv python 连不上内网 LGDB
> `10.10.10.15:7899`，报 `[Errno 65] No route to host`。
> 本文是三轮对照实验的完整结论，用于替换早期「Apple 签名即可豁免」的粗略说法。

## 一、现象

同机、同目标地址 `10.10.10.15:7899`、同一瞬间，不同上下文结果相反：

| 上下文 | ad-hoc 签名 python | Apple 签名 python | 结论 |
|--------|-------------------|------------------|------|
| launchd（默认会话） | ✅ OK | ✅ OK | 都通 |
| Hermes gateway（`hermes cron run`） | ❌ Errno 65 | ✅ OK | 仅 Apple 通 |
| WorkBuddy 自己的 shell | ❌ Errno 65 | ✅ OK | 仅 Apple 通 |

关键澄清：`Errno 65` 是 `EHOSTUNREACH`，**不是权限错误**。表象像路由故障
（ping/ARP 正常、超时极短），实为内核网络栈层的拦截。

## 二、机制（Apple 官方口径）

依据 macOS 15（Sequoia）引入的 Local Network Privacy（Apple TN3179），
按**代码签名身份**分档放行：

| 档位 | 特征 | 表现 |
|------|------|------|
| 平台组件 | `Platform identifier=16`，Apple 根证书签发 | 直接放行 |
| 有 Team ID 的签名 | Developer ID / Apple 正式签名 | 进 TCC，可授权 |
| ad-hoc 签名 | `Signature=adhoc`，`TeamIdentifier=not set` | 无稳定身份，静默拒绝 |
| 无签名 | `code object is not signed at all` | 静默拒绝 |

ad-hoc 只是**完整性戳**（证明二进制构建后未被篡改），不证明发布者身份——
`Identifier` 是内容哈希（cdhash），不是命名实体。第三方拿不到 Apple 的私有签名证书，
永远签不出平台组件。

### 上下文相关性

判定不只看目标二进制，**责任链（responsible process）**同样决定结果。
Apple DTS 在开发者论坛的明确说明：

> "On macOS, local network privacy is not enforced for command-line tools run from
> Terminal. ... This privilege seems to extend to child processes."

即：**从终端启动的命令行工具及其子进程被豁免**；而 GUI 应用派生的进程链
（如 App 内 spawn 出的 CLI）不豁免，需走 TCC 授权。

这解释了同一台机器上：
- `launchctl submit` / `launchctl bootstrap` 起的 job → 豁免生效（实测 ad-hoc 也能通）
- WorkBuddy.app 内 spawn 的 shell → 不豁免（ad-hoc 被拒）
- Hermes gateway 经 `/usr/bin/osascript` 中转 → 责任链归属 GUI 应用侧，不豁免

## 三、实测签名档位矩阵（launchd 默认会话）

| 二进制 | Identifier | TeamIdentifier | 结果 |
|--------|-----------|----------------|------|
| `/Library/Developer/CommandLineTools/.../python3.9` | `com.apple.python3` | `59GAB85EFG`（Apple） | ✅ |
| `/usr/local/bin/python3.13`（python.org 官方版） | `python3` | `BMM5U3QVKW`（Python Software Foundation） | ❌ |
| `.../Python.app/Contents/MacOS/Python` | `org.python.python` | `BMM5U3QVKW` | ❌ |
| `/usr/local/bin/python3.11`（Homebrew） | `python3-55554944…`（cdhash） | `not set`（ad-hoc） | ✅ |
| `~/.local/bin/python3.12`（uv） | — | 无签名 | ❌ |

**重要修正**：Developer ID 签名**不等于**豁免。官方 python3.13 有
Developer ID + Apple 公证链（`Developer ID Application: Python Software Foundation
(BMM5U3QVKW)` → `Developer ID Certification Authority` → `Apple Root CA`），
在 Hermes gateway 上下文里**依然被拦**。仅当它以 `.app` bundle 身份在
GUI 会话中首次发起访问时，才会进 TCC 走授权弹窗——而 Hermes 是无 GUI 的后台链路，
拿不到弹窗机会。

## 四、被排除的假设（均实测证伪）

- 不是沙箱拦截：`dangerouslyDisableSandbox=true` 复测仍 Errno 65
- 不是代理问题：`urllib.request.getproxies()` / `scutil --proxy` 均无代理；
  显式设 `http_proxy=10.10.10.253:1080` 与 `127.0.0.1:7899` 均无效
- 不是路由问题：`10.10.10/24` 在 en0，`.15` 有 ARP 项，`/usr/bin/nc` 直连 OK
- 不是 LGDB 服务故障：`len 每日板块`=360（0.013s）、`len 日k`=19913472（20.9s，大表正常）
- 不是环境变量问题：Hermes `build_subprocess_env` 只做密钥清洗，不涉网络策略
- 不是 TCC 授权缺失：用户与系统 TCC.db 里 `kTCCServiceLocalNetwork` 记录数均为 **0**，
  说明根本没有走 TCC 授权路径，是直接被拒

## 五、两条可用通道

### 通道 A：Apple 签名解释器（已落地）

`scripts/trading/.venv-apple` 用 `/usr/bin/python3 -m venv` 建立，
其 `bin/python3` 是**符号链接**直指
`/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3.9`
（`Identifier=com.apple.python3`），因此在受限上下文中 LGDB 连通性恢复。

- 依赖：`requests` 2.32.5、`beautifulsoup4` 4.15.0、`urllib3<2`
  （避开 LibreSSL 的 NotOpenSSLWarning 污染 stderr）
- 版本约束：Python 3.9.6 足够——已全量扫描 `scripts/trading/scripts/*.py`，
  **无 3.10+ 专属语法**（无 PEP604 `|`、无 `match`）
- 重建脚本：`scripts/trading/build_apple_venv.sh`（已实跑验证）

### 通道 B：curl 子进程

在受限上下文中，Apple 签名的 `/usr/bin/curl` 始终可用，
经它代理 LGDB 请求亦全部成功（实测 `len` / `vals` / `keys` 四种命令，http=200）。

| 命令 | 结果 |
|------|------|
| `len 日k` | 19913472（http=200，19.5s，大表正常） |
| `len 每日板块` | 360（http=200，0.008s） |
| `vals 每日板块` | 45041 bytes（http=200） |
| `keys 基金净值` | 1816 bytes（http=200） |

通道 B 优点：可与任意 Python 版本共存，不锁定在 3.9.6；
缺点：需改 `lgdb_client._http()` 这一收口点，影响 23 个脚本（12 个 import `lgdb_reader`，
11 个 import `lgdb_client`），回归面比通道 A 大。

## 六、版本可及性（2026-10-21 实测）

| 项 | 现状 |
|----|------|
| macOS | 15.8.1 (24H32) |
| Command Line Tools | 16.4.0.0.1.1747106510 |
| CLT 内置 Python | **仅 3.9.6**，无其它版本（`Versions/` 下只有 `3.9`） |
| `softwareupdate --list` | 仅 macOS Tahoe 26.7.1 可升；**无独立 CLT 更新项** |

**Apple 已弃用内置脚本运行时**（Apple DTS 论坛原话："scripting language runtimes
built into macOS have been deprecated since macOS 10.15"）。
即便升到 macOS 26 + Xcode 26，CLT 内置 Python 仍是 3.9.6——Apple 明确表示
这是有意为之，不会跟进上游版本。因此**「等 Apple 出新版本」这条路不存在**。

## 七、结论与建议

1. 当前 `.venv-apple`（通道 A）方案**正确且已验证**，无需改动
2. 官方 python3.13 虽签名档位更高，但在 Hermes 这类无 GUI 后台链路里**同样被拦**，
   换用它不能解决问题
3. 唯一能根治的方向是**改 Hermes gateway 的启动链**（去掉 `osascript` 中转，
   使责任链不归属 GUI 应用），或走通道 B（curl 代理）
4. 长期看，最省事的仍是通道 A：CLT 3.9.6 由 Apple 维护、签名稳定、体积为零

## 附：相关文件

| 路径 | 作用 |
|------|------|
| `scripts/trading/.venv-apple/` | Apple 签名 venv（gitignored） |
| `scripts/trading/build_apple_venv.sh` | `.venv-apple` 重建脚本 |
| `scripts/trading/scripts/system_health_check.sh` | 优先用 `.venv-apple`，回退 `.venv` |
| `~/.hermes/scripts/system_health_check.sh` | Hermes wrapper（exec 仓内真身） |
| `docs/health-check-stale-assertions-2026-10-21.md` | 3 项过期断言诊断报告 |
