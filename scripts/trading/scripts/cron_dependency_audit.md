# Cron 定时任务 数据依赖追踪报告

## 数据库表存在状态（trading_data.db）

| 表名 | 状态 | 列数 | 用途 |
|------|------|------|------|
| `etf_klines` | ✅ 存在 | 18 | ETF日K线数据 |
| `stock_klines` | ✅ 存在 | 18 | 个股日K线数据 |
| `minute_klines_v2` | ✅ 存在 | 15 | 5分钟K线数据 |
| `user_holdings` | ✅ 存在 | 15 | 用户持仓数据 |
| `user_trades` | ✅ 存在 | 19 | 用户交易记录 |
| `user_account_daily` | ✅ 存在 | 8 | 账户资产日数据 |
| `daily_sectors` | ✅ 存在 | 15 | 行业板块数据 |
| `daily_concepts` | ✅ 存在 | 15 | 概念板块数据 |
| `daily_sentiment` | ✅ 存在 | 7 | 情绪数据 |
| `etf_index_map` | ✅ 存在 | 11 | ETF-指数映射 |
| `m3_tracking` | ✅ 存在 | 15 | M3策略跟踪 |
| `etf_info` | ✅ 存在 | 3 | ETF名称信息 |
| `daily_lhb` | ✅ 存在 | - | 龙虎榜数据 |
| `daily_margin` | ✅ 存在 | - | 两融数据 |
| `daily_market` | ✅ 存在 | - | 大盘数据 |
| `north_bound` | ✅ 存在 | - | 北向资金 |
| `collect_log` | ✅ 存在 | - | 采集日志 |
| `concept_stock_map` | ✅ 存在 | - | 概念股票映射 |
| `stock_sector_map` | ✅ 存在 | - | 股票板块映射 |
| `market_klines` | ❌ 不存在 | - | ~~大盘K线~~（已删除） |

---

## 各定时任务完整依赖表

### 1. TradingAgents-astock 每日更新检查
- **Cron**: `0 2 * * *`
- **Shell**: `check_update.sh` (git操作)
- **DB读取**: 无
- **DB写入**: 无
- **外部API**: 无
- **引用文件**: 无
- **问题**: 无（纯git pull操作）

---

### 2. A股周末交易复盘
- **Cron**: `0 10 * * 6`
- **类型**: agent模式，无固定脚本
- **DB读取**: N/A (agent模式，由AI自行查询)
- **DB写入**: N/A
- **外部API**: N/A
- **问题**: 无（无脚本可追踪）

---

### 3. 09:30 竞价快报（仅持仓时）
- **Cron**: `30 9 * * 1-5`
- **Shell链**: `opening_call_report.sh` → `/vol1/1000/appdata/trading/scripts/opening_call_report.sh` → `opening_call_report.py`
- **DB读取**:
  - `user_holdings` — `get_holdings_status()` → `get_holdings()` → `SELECT code, name, qty, avg_cost, peak_price, stop_loss, original_cost FROM user_holdings WHERE snapshot_date=(SELECT MAX(snapshot_date) FROM user_holdings) AND qty > 0`
- **DB写入**: 无
- **外部API**:
  - 腾讯实时行情: `http://qt.gtimg.cn/q={prefix}{code}` (个股+指数)
- **引用**:
  - `trading_common` (get_holdings_status, get_market_snapshot, get_realtime)
- **问题**:
  - `system_health_check.py` 在 `~/.hermes/scripts/` 下找此.py文件，实际文件在 `/vol1/1000/appdata/trading/scripts/` → 健康检查报告"不存在"是误报

---

### 4. 11:30 午间扫描
- **Cron**: `30 11 * * 1-5`
- **Shell链**: `midday_scan.sh` → `midday_scan.py`
- **DB读取**:
  - `daily_sentiment` — `SELECT limit_up_count, limit_down_count, broken_up_count, strong_count FROM daily_sentiment WHERE date=?`
  - `user_holdings` — 通过 `get_holdings_status()`
  - `daily_sectors` — 通过 `_fallback_sectors_from_db()` (兜底): `SELECT sector_name, change_pct, capital_flow, amount, volume FROM daily_sectors WHERE date=? ORDER BY change_pct DESC`
- **DB写入**: 无
- **外部API**:
  - 腾讯实时行情: `http://qt.gtimg.cn/q={prefix}{code}` (指数、个股)
  - 同花顺板块实时排行: `http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/1/ajax/1/`
- **引用**:
  - `trading_common` (get_sectors_realtime, get_market_snapshot, get_holdings_status, match_etf_for_sector, check_success_domain)
  - `db` (get_conn)
- **问题**:
  - `system_health_check.py` 同样在 ~/.hermes/scripts/ 下检查此.py文件 → 误报"不存在"

---

### 5. 每周数据库VACUUM
- **Cron**: `0 2 * * 0`
- **Shell链**: `weekly_vacuum.sh` → `weekly_vacuum.py`
- **DB读取**: 仅文件大小检查 (`os.path.getsize(DB_PATH)`)
- **DB写入**: `VACUUM` (压缩整个数据库)
- **外部API**: 无
- **引用**: `db` (get_conn), `config` (setup_logging, settings)
- **已知问题**:
  - **⚠️ 最近一次执行失败** — `sqlite3.OperationalError: database is locked` (并发写入导致VACUUM锁冲突)
  - VACUUM需要独占锁，建议加 `timeout=60000` 或错峰执行

---

### 6. 系统健康检查（每日16:30）
- **Cron**: `30 16 * * 1-5`
- **Shell链**: `system_health_check.sh` → `system_health_check.py`
- **DB读取**:
  - `daily_sectors` — `SELECT MAX(date) FROM daily_sectors`; `SELECT sector_name, capital_flow FROM daily_sectors WHERE date=(SELECT MAX(date) FROM daily_sectors) ORDER BY rank LIMIT 5`; `SELECT volume, vol_ratio, amount FROM daily_sectors LIMIT 1`
  - `etf_klines` — `SELECT MAX(date) FROM etf_klines`
  - `sqlite_master` — `SELECT name FROM sqlite_master WHERE type='table'`
- **DB写入**: 无
- **外部API**: 无（纯系统检查）
- **引用**: `db` (get_conn), `config` (setup_logging, settings)
- **💥 重大问题**:
  1. **路径错误** — `SCRIPTS = os.path.expanduser("~/.hermes/scripts")`，然后在 `~/.hermes/scripts/` 下寻找 `trading_common.py`、`opening_call_report.py` 等。所有脚本实际在 `/vol1/1000/appdata/trading/scripts/` → **全部9个语法检查均误报"不存在"**
  2. **功能测试路径也错误** — 使用 `SCRIPTS` 变量插入 path，导致 `trading_common` 导入测试和 `get_holdings_status` 测试均失败
  3. **`opening_call_report` 功能测试路径错误** — 直接在 `~/.hermes/scripts/opening_call_report.py` 执行，文件不存在

---

### 7. 同步 Hermes Cron 脚本到 trading/cron
- **Cron**: `0 0 * * *`
- **Shell链**: `sync_cron_to_trading.sh` → `sync_cron_to_trading.sh`
- **DB读取**: 无
- **DB写入**: 无
- **外部API**: 无
- **问题**: 无（纯rsync操作）

---

### 8. 5分钟K线采集（15:10）
- **Cron**: `10 15 * * 1-5`
- **Shell链**: `collect_5min_kline.sh` → `collect_5min_kline.sh` → `minute_kline_collect.py`
- **DB读取**:
  - `etf_index_map` — `SELECT DISTINCT eim.sina_code, eim.index_name FROM etf_index_map eim WHERE eim.etf_code IN (...) AND eim.sina_code IS NOT NULL AND eim.sina_code != '' AND eim.data_available = 1`
- **DB写入**:
  - `minute_klines_v2` — `INSERT OR REPLACE INTO minute_klines_v2 (code, date, time, open, high, low, close, volume, amount, frequency, source) VALUES (...)` (ETF 5分钟K线 + 行业指数5分钟K线)
- **外部API**:
  - 新浪5分钟API: `http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={prefix}{code}&scale=5&ma=no&datalen=200`
- **引用**: `db`, `config`, `retry_utils` (requests_get)
- **问题**:
  - `etf_index_map` **表仍存在** — 之前的"已删除"担忧已解决，表正常
  - **⚠️ 注意**: 若 `etf_index_map.data_available=0` 或 `sina_code` 为空，行业指数部分会静默跳过

---

### 9. 日K线增量采集（18:00）
- **Cron**: `0 18 * * 1-5`
- **Shell链**: `collect_daily_kline.sh` → `daily_kline_incremental.py`
- **DB读取**:
  - `stock_klines` — `SELECT DISTINCT code FROM stock_klines ORDER BY code` (获取个股池); `SELECT 1 FROM stock_klines WHERE code=? AND date=? AND source='baostock' LIMIT 1`
  - `etf_klines` — `SELECT DISTINCT code FROM etf_klines ORDER BY code` (获取ETF池); `SELECT 1 FROM etf_klines WHERE code=? AND date=? AND source='sina' LIMIT 1`
- **DB写入**:
  - `stock_klines` — `INSERT OR REPLACE INTO stock_klines (code, date, open, high, low, close, preclose, volume, amount, turnover_rate, pctChg, peTTM, pbMRQ, isST, adjust_type, source) VALUES (...)` (Baostock QFQ日K)
  - `etf_klines` — `INSERT OR REPLACE INTO etf_klines (code, date, open, high, low, close, volume, amount, turnover_rate, adjust_type, source, preclose, pctChg, quality_score, peTTM, pbMRQ, isST) VALUES (...)` (新浪日K)
- **外部API**:
  - Baostock: `bs.query_history_k_data_plus()` + `bs.login()` / `bs.logout()`
  - 新浪日K: `http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={prefix}{code}&scale=240&ma=no&datalen=2000`
- **引用**: `config`, `db` (DB_PATH), `baostock`
- **问题**:
  - **⚠️ 最近一次退出码143（SIGTERM）** — 采集超时被kill。Baostock个股采集300+只股票，耗时过长，cron可能设了超时限制
  - 每日重复采集全量个股池（300+只），即使已有今日数据也扫描一遍

---

### 10. 14:50 S8 合并动量信号
- **Cron**: `50 14 * * 1-5`
- **Shell链**: `s8_live_signal.sh` → `s8_live_signal.py`
- **DB读取**:
  - `etf_klines` — `SELECT date, close, high, low FROM etf_klines WHERE code=? ORDER BY date DESC LIMIT ?` (25条)
  - `user_holdings` — `SELECT code, qty, avg_cost, peak_price, current_price FROM user_holdings WHERE qty > 0 AND code IN (...) ORDER BY snapshot_date DESC LIMIT 1`
- **DB写入**: 无
- **外部API**: 无（只读DB分析）
- **引用**: `~/.hermes/scripts/feishu_card_sender` (send_card，用于发送飞书卡片)
- **问题**:
  - 直接 `import` 来自 `~/.hermes/scripts/` 的 `feishu_card_sender` — 该模块需存在且兼容
  - 使用 `sys.path.insert(0, os.path.expanduser("~/.hermes/scripts"))` 导入 — **需确认 feishu_card_sender.py 是否存在**
  - 曾被报"不存在"—但文件 `/vol1/1000/appdata/trading/scripts/s8_live_signal.py` 确认存在（279行）

---

### 11. 半导体消费电子冲高卖出监控
- **Cron**: `*/10 9-14 * * 1-5`
- **Shell链**: `track_sell_opportunity.sh` → `track_sell_opportunity.py`
- **DB读取**: 无（使用本地JSON状态文件）
- **DB写入**: 无
- **外部API**:
  - 腾讯实时行情: `http://qt.gtimg.cn/q={batch}` (获取512480和159732实时价)
- **引用**: `requests`, `json`, `re`
- **问题**:
  - 状态文件: `~/.hermes/profiles/analyst/scripts/.track_sell_state.json` — 需要写权限
  - 仅在交易时段 (9:15-11:30, 13:00-15:00) 工作
  - 无DB依赖，纯实时API作业

---

### 12. M3尾盘操作建议（14:45）
- **Cron**: `45 14 * * 1-5`
- **Shell链**: `preclose_decision.sh` → `preclose_decision.py`
- **DB读取**:
  - `etf_info` — `SELECT code, name FROM etf_info`
  - `user_holdings` — 通过 `get_holdings_status()` → `get_holdings()`
  - `user_account_daily` — `SELECT total_asset, position_value FROM user_account_daily ORDER BY date DESC LIMIT 1`
  - `daily_sectors` — `SELECT DISTINCT date FROM daily_sectors WHERE date<? ORDER BY date DESC LIMIT 10`; `SELECT change_pct FROM daily_sectors WHERE date=? AND sector_name=?`
  - `etf_index_map` — `SELECT etf_code, sina_code FROM etf_index_map WHERE data_available=1` (M3动量计算)
  - `etf_klines` — 通过 `trading_common.compute_m3_momentum()` / `calc_m3_signal()` 读取
- **DB写入**: 无（只读，生成报告文本）
- **外部API**:
  - 腾讯实时行情: `http://qt.gtimg.cn/q={batch}` (批量ETF + 个股)
  - 同花顺板块实时排行: `http://q.10jqka.com.cn/thshy/index/field/199112/order/desc/page/1/ajax/1/`
  - 新浪5分钟K线: 通过 `sina_5min_analysis.fetch_5min()` → 新浪API
- **引用**:
  - `trading_common` (get_sectors_realtime, get_market_snapshot, get_holdings_status, match_etf_for_sector, check_success_domain, get_realtime, compute_holdings_advice, SECTOR_TO_ETF, fetch_index_daily, calc_momentum_from_prices, compute_m3_momentum, fetch_live_prices, _api_code, calc_momentums, get_m3_holdings, calc_risk, calc_m3_signal, M3Signal)
  - `config` (settings)
  - `sina_5min_analysis` (fetch_5min, describe_volume_price)
  - `db` (get_conn)
- **问题**:
  - **`sina_5min_analysis` 导入路径问题**: 代码先插入了 `~/.hermes/scripts/` 到 path，但文件在 `/vol1/1000/appdata/trading/scripts/`。实际因为早先插入的 `os.path.dirname(__file__)` 优先，导入成功但路径冗余
  - 依赖链很深 — 任一上游函数(Baostock/新浪/同花顺)异常都会导致报告生成失败

---

### 13. 板块持续性复盘（16:00）
- **Cron**: `0 16 * * 1-5`
- **Shell链**: `daily_board_report.sh` → `daily_board_report.py`
- **DB读取**:
  - `daily_sectors` — `SELECT DISTINCT date FROM daily_sectors WHERE ... ORDER BY date DESC LIMIT 5`; `SELECT date, sector_name, change_pct, volume_ratio FROM daily_sectors WHERE date IN (...) ORDER BY date, rank`
  - `daily_concepts` — `SELECT date, concept_name, change_pct, volume_ratio FROM daily_concepts WHERE date IN (...) ORDER BY date, rank`
  - `user_holdings` — `SELECT code, name, qty, avg_cost, peak_price, drawdown, stop_loss, COALESCE(original_cost, avg_cost) FROM user_holdings WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM user_holdings)`
  - **`market_klines`** (❗已删除的表) — `SELECT date, close FROM market_klines WHERE index_code='000001' AND date>=? ORDER BY date DESC LIMIT 20`
  - `etf_klines` — `SELECT close FROM etf_klines WHERE code=? ORDER BY date DESC LIMIT 20` (MA20)
- **DB写入**: 无
- **外部API**:
  - 腾讯实时行情: `http://qt.gtimg.cn/q={prefix}{code}` (ETF实时价、持仓个股)
  - 概念ETF映射文件: `/vol1/1000/appdata/trading-agents/scripts/concept_etf_map.json`
- **引用**: `db` (get_conn), `config`, `retry_utils` (requests_get)
- **💥 重大问题**:
  1. **`market_klines` 表不存在** — 在 `detect_market_state()` 中读取 `market_klines WHERE index_code='000001'`。代码有 `try-except sqlite3.OperationalError` 捕获异常，降级返回"震荡市(缺数据)"。**不致命但功能降级** — 熔断检测、大盘状态判定均失效
  2. 建议修复: 改用 `etf_klines WHERE code='000001'` 替代 `market_klines`

---

### 14. 交易行为复盘（19:00）
- **Cron**: `0 19 * * 1-5`
- **Shell链**: `daily_review.sh` → `daily_review.py`
- **DB读取**:
  - `m3_tracking` — `SELECT * FROM m3_tracking WHERE date=? ORDER BY rowid DESC LIMIT 1`; `SELECT * FROM m3_tracking ORDER BY date DESC LIMIT 1` (兜底); `PRAGMA table_info(m3_tracking)`
  - `user_holdings` — `SELECT MAX(snapshot_date) FROM user_holdings`; `SELECT code, qty, avg_cost, current_price, unrealized_pct, market_value FROM user_holdings WHERE snapshot_date=? AND qty>0 AND current_price>0`; `SELECT avg_cost, unrealized_pct FROM user_holdings WHERE code=? AND snapshot_date=(SELECT MAX(snapshot_date) FROM user_holdings)`
  - `etf_klines` — `SELECT MAX(date) FROM etf_klines WHERE code='000001'`; `SELECT code, date, close FROM etf_klines WHERE code IN ('000001','399001','399006') AND date=?`; `SELECT close FROM etf_klines WHERE code=? AND date<? ORDER BY date DESC LIMIT 1`
  - `user_trades` — `SELECT trade_time, action, qty, price, amount, fee, note FROM user_trades WHERE code=? AND trade_date=? ORDER BY trade_time`
- **DB写入**: 无
- **外部API**: 无（纯DB分析）
- **引用**: `db` (get_conn), `config` (setup_logging)
- **问题**:
  - 使用 `etf_klines` 查询指数'000001'/'399001'/'399006' — 这些指数数据是否在 `etf_klines` 表中存在需验证。但 **`daily_kline_incremental.py` 只写入ETF代码段(15/16/51/56/58开头)**，不写入指数代码 → `etf_klines` 中可能没有 `000001`/`399001`/`399006`数据 → `get_market_snapshot()` 可能返回空

---

### 15. 情绪数据采集（15:35）
- **Cron**: `35 15 * * 1-5`
- **Shell链**: `akshare_collect.sh` → `akshare_collect.py`
- **DB读取**: 无（先采集后写入）
- **DB写入**:
  - `daily_sentiment` — `INSERT OR REPLACE INTO daily_sentiment (date, limit_up_count, limit_down_count, broken_up_count, strong_count, activity_score) VALUES (?, ?, ?, ?, ?, ?)`
  - `daily_lhb` — `INSERT OR REPLACE INTO daily_lhb (date, code, name, reason, close, chg_pct, net_buy) VALUES (?, ?, ?, ?, ?, ?, ?)`
- **外部API**:
  - akShare: `ak.stock_zt_pool_em(date=...)` (涨停)
  - akShare: `ak.stock_zt_pool_dtgc_em(date=...)` (跌停)
  - akShare: `ak.stock_zt_pool_zbgc_em(date=...)` (炸板)
  - akShare: `ak.stock_zt_pool_strong_em(date=...)` (强势股)
  - akShare: `ak.stock_market_activity_legu()` (市场活跃度)
  - akShare: `ak.stock_lhb_detail_em(start_date=..., end_date=...)` (龙虎榜)
- **引用**: `db` (get_conn), `config` (setup_logging)
- **问题**:
  - 使用 `trading-agents` venv (pip install akshare)
  - akShare 各接口有时效性和反爬限制

---

### 16. 周日雷达周报
- **Cron**: `0 21 * * 0`
- **类型**: agent模式，无固定脚本
- **问题**: 无（无脚本可追踪）

---

### 17. 每日财经+机会分析
- **Cron**: `30 8 * * 1-5`
- **类型**: agent模式，无固定脚本
- **问题**: 无（无脚本可追踪）

---

## 汇总发现的问题

### 🔴 严重问题

| # | 问题 | 影响 | 修复建议 |
|---|------|------|----------|
| 1 | **`system_health_check.py` 路径错误** — 在 `~/.hermes/scripts/` 下查找 Python 脚本，所有脚本在 `/vol1/1000/appdata/trading/scripts/` | 13项检查全部误报失败，健康检查不可信 | 将 `SCRIPTS` 改为 `/vol1/1000/appdata/trading/scripts/` |
| 2 | **`daily_board_report.py` 引用已删除的 `market_klines` 表** | 大盘状态判定、熔断检测降级为"震荡市(缺数据)" | 改用 `etf_klines WHERE code='000001'` |
| 3 | **`daily_review.py` 从 `etf_klines` 查询指数代码** (000001/399001/399006) | 日K线采集脚本只写入ETF代码段，不写入指数数据 → 大盘快照可能为空 | 确认 `etf_klines` 中是否有指数数据或改用 `daily_market` 表 |

### 🟡 中等问题

| # | 问题 | 影响 | 修复建议 |
|---|------|------|----------|
| 4 | **`weekly_vacuum.py` 最近一次执行失败** — `database is locked` | VACUUM 未执行，DB碎片未压缩 | 加 `timeout=60000` 或错峰执行 |
| 5 | **`daily_kline_incremental.py` 退出码143** — 采集超时被kill | 日K线增量数据未采集 | 检查cron超时限制，或拆分个股采集批次 |
| 6 | **`preclose_decision.py` 冗余 import path** | 正常执行但路径逻辑混乱 | 统一使用 `/vol1/1000/appdata/trading/scripts/` 路径 |
| 7 | **`s8_live_signal.py` 依赖 `~/.hermes/scripts/feishu_card_sender`** | 导入失败则信号无法发送 | 确认该模块存在 |

### 🟢 已确认可关闭的担忧

| 担忧 | 结论 |
|------|------|
| `market_klines` 表不存在 | ✅ **确认不存在** — `daily_board_report.py` 有 try-except 兜底 |
| `etf_index_map` 已删除 | ❌ **表仍存在** (11列) — `minute_kline_collect.py`、`trading_common.py`、`preclose_decision.py` 均正常读取 |
| `daily_sectors`/`daily_concepts` 引用（行业指数已弃用） | ❌ **表仍存在且活跃使用** — `daily_board_report.py`、`trading_common.py`、`midday_scan.py`、`preclose_decision.py` 均活跃读取 |
| `s8_live_signal.py` 曾报不存在 | ❌ **文件存在** (279行) — 确认在 `/vol1/1000/appdata/trading/scripts/` |
| `opening_call_report.py` + `midday_scan.py` 健康检查报不存在 | ❌ **文件存在** — 是健康检查脚本自身路径错误导致误报 |

