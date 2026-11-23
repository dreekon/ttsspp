# 数据质量检查残留登记（2026-11-23）

本文记录本轮（devflow 交付 + 后续核查）**发现但未修复**的问题，供后续排期。
修复范围之外的判断一律保留原状，只登记不擅自改。

---

## 1. AxData 进程反复卡死（最高优先级，未修复）

**现象**：8666 端口上的 `uvicorn apps.api.main:app` 数分钟到数十分钟后进入
「R 态 + 高 CPU + 巨大 RSS + 所有请求超时」的状态，`/v1/query` 返回 `000`。

**今天两次实例**：

| 时间 | PID | 来源 | 峰值 |
| :--- | :--- | :--- | :--- |
| 12:43 起 | 21102（父进程 `node scripts/dev-api.mjs`）/ 21205（launchd） | **两个来源同时抢 8666** | 24~29GB / 94.5% CPU |
| 14:05 重启后 | 81416（launchd，`0.0.0.0`）/ 81421（dev-api，`127.0.0.1`） | 同上 | 18~20GB / 88~97% CPU |

**关键观察**：

- 同一时刻**总是两个** uvicorn 在跑：一个由 launchd（`com.axdata.webconsole`）拉起，
  一个由 `node scripts/dev-api.mjs` 拉起，两者都监听 8666（`0.0.0.0` 与 `127.0.0.1`）。
- `bash scripts/axdatactl.sh restart` 只发 `kill`（SIGTERM），对已卡死的进程**无效**，
  必须 `kill -9` 才能结束；kill 后看护脚本 6~25 秒内会自动拉起新进程（这是预期行为）。
- 重启后能正常工作一段时间（本次约 11 分钟），随后再次卡死。

**待办**：查清 `dev-api.mjs` 与该卡死是否相关（同一端口双进程本身就是缺陷），
再决定是否给 axdata 加健康探测自动重启。**此项属 axdata 项目本体，不在本仓修复范围。**

---

## 2. AxData `minute` 表没有 offset 语义

**现象**：`POST /v1/query` 的 `offset` 字段被**静默忽略** —— `offset=0` /
`50000` / `100000` 返回完全相同的行（实测首行恒为 `000001.SZ`）。只有 `limit`
生效，且 `QueryRequest.limit` 硬上限 **100000**（超过直接 `422`：
`Input should be less than or equal to 100000`）。

**影响**：单日分钟K 180 万行（7,743 个代码），**无法一次取全**，也无法翻页取全。
因此 `data_quality_check.py` 的分钟K 两域差集改为「按本地 universe 分片 + 精确
filters 取代码集」（见下一条），而不是读全量行。

**待办**：若要真正按行对账分钟K（校验 bar 数/价格），需 axdata 增加 offset 或
流式导出。**本仓不修。**

---

## 3. AxData 多代码 `filters` 的实际语义（未完全定论）

`filters: {"trade_date": "20261120", "ts_code": [c1, c2, ...]}` 在 `daily` 表上
**按代码逐条正确返回**（1~9 个代码逐级实测全部命中）。但 `minute` 表上观察到
不一致现象：

| 请求 | 返回 |
| :--- | :--- |
| `["688089.SH"]` | 242 行 |
| `["600187.SH"]` | 242 行 |
| `["688089.SH", "600187.SH"]` | 484 行（正确） |
| `["600185.SH"]` | **0 行** |
| `["688089.SH", "688496.SH"]` | **0 行** |

配合下面第 4 条（这 8 只当天只有空壳日K 行），最可能的解释是**这 8 只当天确实
没有任何分钟数据**，而不是 filters 语义问题；但「`600185+688089` 返回 242（只命中
688089）」这一点没有反例可对照，**结论留白**。判断分片取数的可靠性时需记着这一层
不确定性：分片只可能少取（漏算缺口），不会多取（不会造假缺口）。

---

## 4. AxData `daily` 含「空壳行」（已登记为 known-gap）

部分 ST/停牌股当日**有行但价格列全空**（`open/close/high/low/vol` 均为 null），
与「当天有成交」的代码混在同一张表。2026-11-20 有 8 只：

```
000635.SZ 英力特    002122.SZ ST汇洲     002717.SZ *ST岭南
600185.SH 珠免集团  600567.SH 山鹰国际   688121.SH *ST卓然
688496.SH *ST清越   688798.SH 艾为电子
```

TSP 日K 对这类代码不落行，因此按代码集合直接对账会误报「源端有/TSP 无」。
体检脚本已内置剔除（`axdata_hollow_codes()`），登记见
`docs/known-gaps.yaml` 的 `axdata-daily-hollow-rows`。**采集侧不跟进**——空壳行
没有价格，落进 TSP 只会污染行情。

---

## 5. 交易日历 `trading_calendar.csv` 停在 2026-10-30（已修，留记录）

`data/trading_calendar/trading_calendar.csv` 是导出件，最后更新
2026-10-30（`source=eltdx`）；而 `data/trading_calendar/all.parquet` 由后端日历服务
维护、已到 **2026-12-31**（`source=szse`，`updated_at=2026-11-21 10:00`）。

原先体检只看 CSV，导致**每天**误报「交易日历陈旧/缺失」。已修：体检改为两份取更晚者
判定（`calendar_stale(..., fresh=...)` + `calendar_open_days_parquet()`，后者用
`backend/.venv` 子进程读 parquet，因为日报跑在无 polars 的 `/usr/bin/python3`）。

**待办（低）**：查 CSV 导出任务为何在 11-01 之后没再跑；`all.parquet` 才是在更新的那份。

---

## 6. 全量 pytest 的 21 个 teardown error（环境性，未修）

`cd backend && ... pytest tests -q` 全量跑：**5768 passed, 13 skipped, 4 xfailed,
21 errors**（605s）。21 个 error 全在 **teardown** 阶段，涉及
`test_paper_arena` / `test_sector_rotation` / `test_live_enriched_std_parity` 等
互不相关的模块，逐个单独跑**全部通过**。

已确认与本次改动无关（本次新增的 `test_data_quality_check.py` 单独跑 31 passed，
三条相关套件 65 passed）。建议后续单独排查 conftest 的 session 级夹具泄漏——
不要在数据质量这条线上继续追。
