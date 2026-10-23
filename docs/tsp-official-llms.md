<!--
  来源: https://tsp.shy313.com/llms.txt
  抓取时间: 2026-10-22 22:06 CST（由 10.10.10.3 侧落盘）
  原文字节: 10633
  sha256: d8caebce6ec637ed0af7352f80bdd1ce4370c1fd79c51eb2306c589b993767b9
  抓取时本实例: v0.3.12 @ http://10.10.10.3:8888（/api/openapi.json?tier=a → 65 路径 / 69 操作）
  用途: 官方文档的离线快照。公网原文会更新，判断上游是否变过，重抓后比对 sha256 即可；
        本文与实例实际行为冲突时，以实例实测为准。
  注意: 文中 PORT=3018 / localhost:3018 为上游示例默认值，本实例端口是 8888；
        MCP 配置里的 TSP_BASE 应填 http://10.10.10.3:8888。
-->

# TSP (tick-stock-panel) 开放平台

> TSP 是自托管、零运维的 A 股智能量化工作台:选股、回测、监控、因子挖掘、AI 助手、Open API、MCP。
> 本文档供 AI/LLM 一次性读取,涵盖项目全貌、部署、门户账户、API Key、开放接口、MCP 接入与扩展架构。
> 主仓库: https://github.com/shy3130/tick-stock-panel (MIT)

## 项目定位

- 名称: TSP / tick-stock-panel,个人开源,A 股量化研究工作台。
- 理念: 数据工程优先——数据源、口径、执行、开放通道自洽;核心能力全部开放成接口。
- 桌面客户端: Windows(TSP-Setup-x64-*.exe 安装向导)/macOS Apple Silicon(dmg,需拖入 Applications + Gatekeeper 放行,数据在 ~/Library/Application Support/TSP,≤v0.3.6 升级先备份包内 data);Linux 无独立安装包,用 GHCR 现成镜像(docker run 一条命令);应用内每小时检查更新提醒(手动下载,无静默自动更新)。
- 明确不做: 不对标同花顺/通达信,无 AI 荐股、无涨停预测;仅供学习研究,不构成投资建议。
- 关键数字: 67 个开放 API 端点、6 档 Token scope、策略全部用户自定义(支持导入 .py 与 AI 生成)、68 列现算指标、12 个 MCP 工具、2400+ 测试全绿。

## 快速部署(任选其一)

```bash
# A. Docker 一条命令(推荐,多架构 amd64/arm64)
docker run -d --name tsp -p 3018:3018 \
  -v ${PWD}/data:/app/data ghcr.io/shy3130/tick-stock-panel:latest
# 打开 http://localhost:3018

# B. 源码 Dev 模式(需 Python>=3.11, Node>=20, uv, pnpm)
git clone https://github.com/shy3130/tick-stock-panel
cd tick-stock-panel && cp .env.example .env && ./dev.sh
```

最常用 .env 配置: `TICKFLOW_API_KEY`(留空=免费 None 模式,有历史日K)、`AI_API_KEY`(留空=关闭 AI)、`PORT=3018`。
数据源: TickFlow 官方 SDK、fuyao(同花顺 REST)、TdxQuant(通达信量化)内置;支持 YAML 自定义 HTTP 源与插件源。

## 门户(本网站)与 API Key

门户负责账户与邀请码;贡献值与 API Key 均为可配置项,默认未开放:

- 注册: 邮箱+密码即可,无需用户名;用户名由邮箱前缀自动派生(清理非法字符,冲突加短后缀)。默认开放注册,无需邀请码;PORTAL_REQUIRE_INVITE=true 可开启邀请制(首位注册用户豁免)。邮箱仅做正则校验与查重(不发验证码)。每个账户自动分配唯一码(形如 TSP-XXXXXXXX),同时是它的邀请码,注册时主动填码双方得贡献值。登录可用邮箱。
- 防机器人: 蜜罐字段 + 表单耗时检测(<3s 拒) + 同 IP 每小时 3 次注册限频;登录同 IP 失败 5 次锁 5 分钟。
- API Key(默认隐藏,PORTAL_FEATURE_KEYS=true 恢复): 前缀 tspk_,明文仅创建时显示一次,服务端只存 SHA-256;可多把、可分别勾选 scope;吊销立即生效。
- 项目是自托管的: 日常调用开放接口请在自己部署的面板「设置→开放接口」创建 Token(tsp_ 前缀)。门户 Key(tspk_)仅对将来托管部署的服务有意义。

## 开放接口(REST, 本地面板自带, 非 SaaS)

- 一句话: 开放接口 = 你自己部署的面板的 HTTP 入口, 调的是你本地的数据; 本站不提供 SaaS 行情服务, 没有云端接口可调。
- 认证: `Authorization: Bearer <token>`;面板密码会话与 Token 网关双通道并行互不影响。
- 限流: 每 Token 默认 120 次/分,超限 429 + Retry-After。
- 错误: 401 无效/吊销,403 scope 不足,429 超限。
- 契约: `GET /api/openapi.json?tier=a` 返回机器可读 OpenAPI(契约快照测试 + CI 守护)。
- SSE 事件流: `POST /api/events/ticket` 换 60 秒一次性票据 → `GET /api/events?ticket=...` 订阅告警(心跳 15s)。

六档 scope:

| scope | 能力 |
| --- | --- |
| read:market | 标的搜索/日K/分时/指数/全市场快照(新 Token 默认) |
| read:analysis | 策略与结果/回测报告/市场环境/告警 |
| read:ext | 扩展数据表 rows/values/schema 查询 |
| write:ext | 扩展表行数据程序化写入(表结构锁死管理面) |
| run:backtest | 提交回测/选股/因子检验任务 |
| paper:trade | 模拟盘读取与下单/撤单(最高敏感,永不默认) |

调用示例:

```bash
curl -H "Authorization: Bearer tsp_xxxx" \
  "http://localhost:3018/api/kline/daily?symbol=600519.SH&limit=10"
```

## MCP 接入(AI 客户端)

把本地面板的开放接口包装成 MCP 工具,Claude/ZCode/Cursor 等 AI 客户端可直接查你的本地行情、市场环境、策略、告警并触发回测。权限裁决复用面板网关(薄桥零业务逻辑);模拟盘交易刻意不交给 AI。

```json
{
  "mcpServers": {
    "tick-stock-panel": {
      "command": "uv",
      "args": ["--directory", "<repo>/mcp-server", "run", "tsp-mcp-server"],
      "env": {
        "TSP_BASE": "http://127.0.0.1:3018",
        "TSP_TOKEN": "tsp_xxxx",
        "TSP_SCOPES": "read:market,read:ext,read:analysis"
      }
    }
  }
}
```

工具清单(按 scope): read:market → search_instrument / get_kline / get_index_kline / get_market_overview;read:analysis → get_regime_state / list_strategies / get_strategy_detail / get_recent_alerts;read:ext → list_ext_tables / query_ext_table;write:ext → write_ext_rows;run:backtest → run_backtest。

## 核心功能域

- 选股引擎: 策略全部用户自定义(趋势/量价涨停/反转波动三类各有代表性做法,原 25 个示例策略随数据目录迁移;新装库为空,支持导入 .py 与 AI 生成),Polars 毫秒级扫全 A 股;分钟策略同池按周期路由;支持 ETF(技术类策略,涨停类股票专有)。
- 指标流水线: 只存 15 列基础数据,读取现算 68 列指标信号;盘后管道默认 15:35 CST 自动重算。
- 回测: 个股/策略组合/自由信号/分钟策略四种模式;T+1/手续费/滑点/止损;净值/夏普/蒙卡回撤;因子归因;结果导出 CSV + 候选一键复测;子进程隔离刷新不丢任务。
- 模拟盘(v0.3.7 重构): 虚拟资金按真实行情向前模拟成交;多账户收益对比榜单(11 列可排序 + 盘中实时估值 + 行展开完整操作台);策略信号自动跟单(入场买入/出场全平,跟监控规则仅固定买/卖);费用与回测同口径(佣金万2.5/印花税千1/滑点5bps);22 个 paper:trade 接口;MCP 刻意不包装交易端点。
- 因子平台: DSL 公式(25 算子/79 字段)、IC/分层/Newey-West 检验、因子↔策略四条联动桥。
- 挖掘: 嵌套样本外因子与策略搜索,候选显式确认才发布,永不自动上线。
- 监控中心: 策略/信号/价格/市场异动/板块/偏离接近度/轮询放量七类规则,另含持仓提醒派生的日期提醒;AND/OR + 冷却去重;弹窗/语音/飞书/企微/Webhook/邮件推送。
- 异动监控: 竞价(盘前风向标+追高风险标记)/盘中(涨停炸板新高放量)/偏移(交易所偏离值口径,主板3日±20%等)。
- 个股分析: 9 类关键价位 + AI 四维分析;连板梯队与概念轮动;盘后 AI 复盘注入龙虎榜。
- AI 对话助手: 21 查询工具 + 4 动作工具(确认卡放行),逐字流式 + 工具足迹可核对;完全解耦扩展模块。

## 扩展式架构(热插拔)

网关居中的开放单体:核心域 8 个(数据底座/能力路由/订阅锚点/策略回测/因子挖掘/环境数据/监控推送/扩展数据+认证)拥有数据与语义;扩展域 5 条通道只消费契约,删除目录即整体卸载:

1. 数据源插件(plugin.yaml + Provider;能力路由矩阵:6 类数据集按源声明能力独立路由,换源不换口径,fail-closed)
2. 扩展数据表(HTTP 拉取/CSV/JSON 写入,自动 schema 发现;数值字段自动注册为因子与信号条件)
3. 自定义策略与信号(data/strategies/ 目录;AI 生成)
4. 页面扩展(11 个官方页单文件扩展 frontend/src/custom/<ns>/extension.tsx, 删目录即卸载、复制即导入;另有 AI 对话助手作扩展机制参考实现,不计入 11 个; 运行时页面插件上传即挂载, 免重建宿主; 扩展字段可配成声明式分析页)
5. 前端插槽 + 后端 custom 模块(frontend/src/custom/<ns>/extension.tsx 与 backend/app/custom/<module>.py,启动自动发现注册;失败只隔离自身;AI 助手即参考实现)

二开分级: L1 配置/策略文件/扩展数据(最低风险) → L2 前端插槽、路由注册;后端小粒度接口(如 NotificationFormatter) → L3 直接改核心源码(最高)。插槽与后端接口用独立 api_version;废弃字段跨大版本保留;升级可用 scripts/upgrade_check.py 只读预检。

关键机制: 能力路由矩阵、交易日探针(节假日自动停轮询)、财务多源 PIT 合并(公告前空值不填0)、回测 spawn worker 隔离、分层缓存、进程内事件总线。

## 给 AI 的任务提示词

部署:

```text
帮我部署开源项目 https://github.com/shy3130/tick-stock-panel 到本机:
克隆到当前文件夹;有 Docker 优先拉 ghcr.io/shy3130/tick-stock-panel:latest 现成镜像,
没有就走 Dev 模式;缺少的依赖帮我一起装好;
最后告诉我浏览器打开哪个地址、需要填哪些 Key。
```

二开(完整规范见 docs/secondary-development.md):

```text
请在 tick-stock-panel 当前仓库中实现:[具体需求]。
先完整阅读 AGENTS.md、CONTRIBUTING.md、docs/secondary-development.md,
检查 git status、真实调用链和现有测试;方案归类 L1/L2/L3 并说明依据;
优先复用现有插槽/接口并用搜索证明其真实存在;保持改动最小,不复制核心页面;
复用现有 API/缓存/查询键,不创建第二套逻辑;完成后列出修改文件、测试结果与升级风险。
```

## 完整文档(GitHub)

- docs/deployment.md 部署;docs/configuration.md 配置;docs/features.md 功能手册;操作说明书.md 全功能操作手册
- docs/strategy.md 策略体系;docs/mining.md 挖掘口径;docs/market-phase.md 市场阶段;docs/paper-trading-plan.md 模拟盘
- docs/custom-data-source.md 自定义数据源;docs/plugin-development.md 插件开发;docs/page-sdk.md 页面插件开发
- docs/open-platform-plan.md 开放平台设计;docs/secondary-development.md 二开指南
- examples/open-api 可运行示例;mcp-server/README.md MCP 配置
- 官网图文教程(tsp.shy313.com): /workflow 一条龙实战(因子→检验→策略→回测→优化→模拟盘→监控复盘)、/manual 使用手册(列表列配置/各功能页操作/常见问题)、/strategy-guide 创建策略、/factor-guide 因子使用、/extensions 页面插件与扩展页面、/guide 上手指南

## 免责声明

仅供学习与量化研究,不构成任何投资建议;回测结果不代表未来收益;A 股有风险,入市需谨慎;数据准确性以数据源官方为准。
