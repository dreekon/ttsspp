"""API 开放网关 — Token 请求的网络门禁、scope 校验与限流 (docs/open-platform-plan.md §4-5)。

Token 通道有两道闸, 认证中间件按序调用:
  1. token_network_verdict(client_ip) — 网络门禁: 默认仅本机/内网可调,
     公网来源直接 403 (不消耗限流额度, 也不向公网探测者泄露 Token 有效性)。
  2. evaluate(data_dir, method, path, plaintext) — 验 Token → scope → 限流,
     得到放行 / 401 / 403 / 429 的裁决与响应头。UI 会话完全不经过本模块。

规则表按顺序匹配 (方法 + 路径前缀); 未命中 = 不对外开放 (403)。
刻意不放进规则表的: SSE 流端点 (EventSource 无法带 Authorization 头,
V2 用短期票据解决)、watchlist/监控规则管理、数据同步、设置 —— 保持最小开放面。
"""
from __future__ import annotations

import ipaddress
import os
import threading
import time
from collections import deque
from pathlib import Path

from app.services import api_tokens

# (method, 路径前缀, scope) — method 用 "*" 表示任意; 顺序敏感, 具体规则在前
_RULES: list[tuple[str, str, str]] = [
    # read:market — 行情读取
    ("GET", "/api/kline/instruments/search", "read:market"),
    ("GET", "/api/kline/daily", "read:market"),
    ("GET", "/api/kline/minute", "read:market"),
    ("GET", "/api/kline/minute-range", "read:market"),
    ("GET", "/api/intraday/status", "read:market"),
    ("GET", "/api/intraday/indices", "read:market"),
    ("GET", "/api/index/daily", "read:market"),
    ("GET", "/api/index/minute", "read:market"),
    ("GET", "/api/overview/market", "read:market"),
    ("GET", "/api/screener/market-snapshot", "read:market"),
    # 二开扩展 (app/api/s10_premium.py): S10 ETF/LOF 溢价快照 = 现价聚合 + 净值派生,
    # 纯行情读语义, 故归 read:market。
    # 刻意只开 /premium 全路径, 不开 /api/s10 前缀: /config 的 GET(池配置回显) 与
    # POST(改 preferences) 属管理面, 不能让行情 Token 触及。前缀匹配语义是
    # path == prefix or path.startswith(prefix + "/"), 故本条不会连带命中 /api/s10/config。
    ("GET", "/api/s10/premium", "read:market"),
    # read:ext — 扩展数据读取 (Key 状态子路径除外, 属管理面)
    ("GET", "/api/ext-data/collectors", "read:ext"),
    ("GET", "/api/ext-data/schema-all", "read:ext"),
    ("GET", "/api/ext-data/schema/", "read:ext"),
    ("GET", "/api/ext-data/", "read:ext"),
    ("GET", "/api/ext-data", "read:ext"),
    # read:analysis — 策略/回测结果/环境/告警 读取
    ("GET", "/api/strategies", "read:analysis"),
    ("GET", "/api/screener/strategies", "read:analysis"),
    ("GET", "/api/screener/cached", "read:analysis"),
    ("GET", "/api/screener/limit-ladder", "read:analysis"),
    ("GET", "/api/backtest/status", "read:analysis"),
    ("GET", "/api/backtest/candidates", "read:analysis"),
    ("GET", "/api/backtest/factor/columns", "read:analysis"),
    ("GET", "/api/regime", "read:analysis"),
    ("GET", "/api/alerts", "read:analysis"),
    # 上游扩展面 (app/api/definitions.py + app/api/position_policies.py +
    # app/api/config_backup.py, v0.3.19 引入)。读面与已开放的
    # /api/strategies/{id}/source、/bundle 同敏感级 (都回显用户代码), 归 read:analysis。
    # ⚠️ 全部使用全路径: 前缀写法 ("/api/backtest/position-policies") 会连带放开
    # 其下的 POST(保存) 与 DELETE, 等于把写权限交给只读 Token。
    ("GET", "/api/definitions", "read:analysis"),
    # 导入冒烟: 只做安全校验/结构解析/合成编译, 不落盘 (无写入面)。
    ("POST", "/api/definitions/smoke", "read:analysis"),
    ("GET", "/api/backtest/position-policies", "read:analysis"),
    # 模板是静态常量表, 不读用户数据。
    ("GET", "/api/backtest/position-policies/templates", "read:analysis"),
    # 保存前预检: 三关校验 (安全/结构/冒烟), 不落盘。
    ("POST", "/api/backtest/position-policies/validate", "read:analysis"),
    # 单条回显: 返回该策略的完整用户代码, 与 /api/strategies/{id}/source 同级。
    # 必须写全前缀形式才能命中动态段; 只对 GET 生效, POST/DELETE 由下方写规则接管。
    ("GET", "/api/backtest/position-policies/", "read:analysis"),
    # 配置备份导出: 内容含策略/监控/偏好, 与 /bundle 同级; 敏感类别 (secrets/auth)
    # 默认不导出, 必须显式传 categories=secrets 才打包明文密钥。
    ("GET", "/api/config-backup/export", "read:analysis"),
    # write:config — 用户配置面写入 (与 write:ext 的「写数据行」刻意分开)
    # 仓位策略保存: 三关校验全过才落盘, 且落盘即 exec 执行用户代码。
    ("POST", "/api/backtest/position-policies", "write:config"),
    ("DELETE", "/api/backtest/position-policies", "write:config"),
    # 备份导入: inspect 只预览不写; apply 覆写本机配置并热重载引擎, 可含明文密钥。
    ("POST", "/api/config-backup/inspect", "write:config"),
    ("POST", "/api/config-backup/apply", "write:config"),
    # run:backtest — 触发计算任务
    ("POST", "/api/screener/run", "run:backtest"),
    ("POST", "/api/screener/run_preset", "run:backtest"),
    ("POST", "/api/screener/run_all", "run:backtest"),
    ("POST", "/api/backtest/run", "run:backtest"),
    ("POST", "/api/backtest/factor/run", "run:backtest"),
    ("POST", "/api/backtest/factor/batch", "run:backtest"),
    ("POST", "/api/backtest/strategy/run", "run:backtest"),
    # paper:trade — 模拟盘全部 (读+写一体, 单一 scope 简化心智)
    ("*", "/api/paper", "paper:trade"),
    # events — 换取 SSE 短期票据: 任意有效 Token 即可 (票据只继承已有 scope,
    # 不放大权限, 故此处用 "*" 表示"仅需认证", 不做 scope 校验)
    ("POST", "/api/events/ticket", "*"),
    # SSE 流本体: 网关只做标记 (契约可见); 真正凭证是 query 里的票据,
    # 由端点内校验 (EventSource 带不了 Authorization 头)
    ("GET", "/api/events", "*"),
    # WorkBuddy 定时任务报告推送: 需 push:wb scope
    ("POST", "/api/wb/tasks", "push:wb"),
]

# 后缀规则表 — 路径中段含动态段 (如 config_id), 前缀表表达不了"以 X 结尾"语义。
# 限定在 /api/ext-data/ 下, 防止误伤其他路由的巧合后缀。
_SUFFIX_RULES: list[tuple[str, str, str]] = [
    # write:ext — 程序化行数据写入 (结构配置/上传/拉取等管理端点仍不开放)
    ("POST", "/ingest", "write:ext"),
]

_RATE_WINDOW_S = 60.0


def rate_limit_per_min() -> int:
    """每 Token 每分钟上限 (env OPEN_API_RATE_LIMIT_PER_MIN, 默认 120, 范围 1~10000)。"""
    try:
        v = int(os.environ.get("OPEN_API_RATE_LIMIT_PER_MIN", "120"))
        return v if 1 <= v <= 10000 else 120
    except ValueError:
        return 120


# ── 网络门禁: Token 通道默认仅本机/内网 (auth.setup 端点的同源判据) ──

_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")


def _parse_ip(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not host:
        return None
    raw = host.strip()
    if not raw:
        return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def is_loopback(host: str | None) -> bool:
    """是否本机回环地址: localhost / 127.0.0.0/8 / ::1 (含 ::ffff:127.x)。"""
    if not host:
        return False
    if host.strip().lower() == "localhost":
        return True
    addr = _parse_ip(host)
    return addr is not None and addr.is_loopback


def is_local_network(host: str | None) -> bool:
    """是否本机或内网地址: localhost / 回环 / RFC1918 / IPv6 ULA (含 IPv4-mapped IPv6)。

    反向代理(Nginx)场景下 request.client.host 是代理本身(127.0.0.1),
    真实客户端由 _client_ip 经 X-Forwarded-For 从右向左还原(仅当直连 peer 可信时采信)。
    """
    if not host:
        return False
    if host.strip().lower() == "localhost":
        return True
    addr = _parse_ip(host)
    if addr is None:
        return False
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in _RFC1918_NETS)
    return addr in _IPV6_ULA_NET


def token_channel_local_only() -> bool:
    """Token 通道是否仅限本机/内网调用 (env API_TOKEN_LOCAL_ONLY, 默认开)。

    设 0/false/off/no 显式放开 — 供公网 VPS 部署的远程脚本/门户等场景自主选择,
    开放后的数据再分发合规责任由部署者承担(见 docs/configuration.md)。
    """
    return (os.environ.get("API_TOKEN_LOCAL_ONLY", "1").strip().lower()
            not in ("0", "false", "off", "no"))


def token_network_verdict(client_ip: str | None) -> dict | None:
    """Token 通道网络门禁裁决: 公网来源且默认策略未放开 → 403 verdict; 放行 → None。

    返回 None 时调用方继续走 evaluate(); 在 evaluate 之前拦截故不消耗限流额度,
    且公网探测者拿不到 401/403(scope) 差异, 无法探测 Token 有效性。
    """
    if not token_channel_local_only() or is_local_network(client_ip):
        return None
    return {
        "status": 403,
        "detail": (
            "API Token 通道默认仅接受本机/内网请求; 远程调用请经 SSH 隧道"
            "或使用浏览器密码会话。确需公网开放: 设置环境变量"
            " API_TOKEN_LOCAL_ONLY=0 (数据再分发合规责任由部署者承担)"
        ),
        "headers": {},
    }


def required_scope(method: str, path: str) -> str | None:
    """路径+方法 → 所需 scope; None = 该端点不对外开放。

    返回 "*" 表示仅需有效 Token (不做特定 scope 校验)。
    """
    for m, prefix, scope in _RULES:
        if (m == "*" or m == method) and (path == prefix or path.startswith(prefix.rstrip("/") + "/")):
            # read:ext 域内的拉取 Key 状态/配置导出/快照版本子路径属管理面
            # (脱敏也不外露；快照版本是运维元数据, 不进入对外契约)
            if scope == "read:ext" and path.endswith(
                ("/api-key", "/config/export", "/snapshot-status")
            ):
                return None
            return scope
    if path.startswith("/api/ext-data/"):
        for m, suffix, scope in _SUFFIX_RULES:
            if (m == "*" or m == method) and path.endswith(suffix):
                return scope
    return None


# ── 限流: 进程内滑动窗口 (每 token_id 一个 deque; 重启清零无害) ──
_BUCKETS: dict[str, deque[float]] = {}
_BUCKET_LOCK = threading.Lock()


def _allow(key: str, limit: int) -> tuple[bool, int, int]:
    """返回 (是否放行, 剩余额度, 重试等待秒)。"""
    now = time.monotonic()
    with _BUCKET_LOCK:
        q = _BUCKETS.setdefault(key, deque())
        while q and now - q[0] >= _RATE_WINDOW_S:
            q.popleft()
        if len(q) >= limit:
            retry = max(1, int(_RATE_WINDOW_S - (now - q[0])) + 1)
            return False, 0, retry
        q.append(now)
        return True, limit - len(q), 0


def evaluate(data_dir: Path, method: str, path: str, plaintext: str) -> dict:
    """Token 请求裁决: {status: None=放行 | 401/403/429, detail, headers}。"""
    record = api_tokens.verify_token(data_dir, plaintext)
    if record is None:
        return {"status": 401, "detail": "API Token 无效或已吊销", "headers": {}}

    scope = required_scope(method, path)
    if scope is None:
        return {
            "status": 403,
            "detail": f"该端点 ({method} {path}) 未对外开放; 开放清单见 /api/openapi.json?tier=a",
            "headers": {},
        }
    if scope == "*":
        pass  # 仅需有效 Token (票据签发): 已通过认证, 不校验具体 scope
    elif scope not in record.get("scopes", []):
        return {
            "status": 403,
            "detail": f"Token 缺少所需 scope: {scope} (持有: {record.get('scopes', [])})",
            "headers": {},
        }

    limit = rate_limit_per_min()
    ok, remaining, retry = _allow(record["id"], limit)
    if not ok:
        return {
            "status": 429,
            "detail": f"请求超出限额 ({limit}/分钟), {retry} 秒后重试",
            "headers": {"Retry-After": str(retry)},
        }
    return {
        "status": None,
        "detail": "",
        "headers": {
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": str(remaining),
        },
    }
