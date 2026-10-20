# P2 交付审计报告

**审计日期**: 2026-07-16  
**审计范围**: `/vol1/1000/appdata/trading/scripts/` (root dir, 33 .py 文件)  
**审计依据**: 21 项 P2 交付标准清单  

---

## 汇总

| 指标 | Coder 声称 | 实际 | 偏差 |
|------|-----------|------|------|
| 修改文件数 | 34 | 11 | **−23** |
| print→logger | 158 | 0 | **−158** |
| except 分类 | 75 | 0 | **−75** |
| basicConfig→setup_logging | 7 | 7 | 0 ✅（但含 6 个 bug） |

---

## 21 项检查清单

### 一、范围与规模

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 1 | **修改了 34 个文件** | **FAIL** | Git HEAD 仅修改 17 个文件（含 .bak、.pyc），实际 .py 仅 11 个：config.py, daily_review.py, backfill_klines_baostock.py, concept_map.py, daily_kline_incremental.py, proxy_pool.py, proxy_utils.py, sector_map_baidu.py, sector_map_full.py + P1 refactor 的 etf_track_nav/preclose_decision/trading_common/holdings_manager/rebuild_holdings |
| 2 | **158 处 print→logger 转换** | **FAIL** | 实际 0 处转换。`print()` 在根目录 33 个文件中仍剩 **~68 处**：holdings_manager.py(14), minute_kline_collect.py(9), backfill_etf_klines.py(11), proxy_pool.py(8), proxy_utils.py(4), etf_track_nav.py(9), daily_finance_briefing.py(13), system_health_check.py(8), 等。业务逻辑中的 print 完全未动 |
| 3 | **75 处 except 分类** | **FAIL** | 实际 0 处。根目录仍有 **29 处 bare `except:`**（akshare_collect.py×5, daily_board_report.py×2, daily_finance_brief.py×3, proxy_pool.py×4, sector_map_full.py×1, trading_common.py×2, daily_news_ta.py×1, midday_scan.py×1, test_fnos_proxies.py×1）及 **12 处 `except Exception:`**（daily_kline_incremental.py×2, backfill_etf_klines.py×2, db.py×1, preclose_decision.py×1, trading_common.py×2, collect_index_minute.py×1, backfill_index_minute.py×1, etf_track_nav.py×1 |
| 4 | **7 处 basicConfig→setup_logging** | **PASS** | 7 个文件添加了 setup_logging 调用（但 6 个有 bug, 见 #13–17） |

### 二、Print→Logger 正确性

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 5 | 业务逻辑 print 已全部转为 logger.*() | **FAIL** | 见 #2。holdings_manager.py 14 处 print 完全未动，minute_kline_collect.py 9 处 print 全是业务日志语义 |
| 6 | print 仅残留于 `__main__` 或 CLI 输出 | **FAIL** | 大量 print 在业务函数中: holdings_manager.py:25/52/64/69/86/89/102–107, etf_track_nav.py:233/255–258/271/276/303/305, minute_kline_collect.py:104/138/144/160/165/199/205/206/217 |
| 7 | logger 使用正确级别 (info/warning/error) | **N/A** | 无 print→logger 转换发生 |
| 8 | except 块使用 logger.exception() | **FAIL** | 0 处新增 logger.exception()。原有 all_logger.exception() 0 处 |

### 三、Exception 分类

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 9 | 所有 bare `except:` 替换为具体异常类型 | **FAIL** | 29 处 bare except 完全未动 |
| 10 | 所有 `except Exception:` 替换为具体异常类型 | **FAIL** | 12 处 except Exception 完全未动 |
| 11 | except 块记录了异常上下文 | **FAIL** | 大量 except 仅 `pass`、`return`、或赋值 None，无日志 |
| 12 | 异常使用 `logger.exception()` 或 `exc_info=True` | **FAIL** | 0 处新增日志 |

### 四、setup_logging 放置正确性（严重 bug 集中区）

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 13 | setup_logging 在 `__main__` 块中、main() 之前调用 | **FAIL** | 6/7 文件有 bug：backfill_klines_baostock.py:161 在 main() 之后；concept_map.py:198 在 main() 之后；daily_kline_incremental.py:188 在 main() 之后；sector_map_full.py:277 在 main() 之后；**sector_map_baidu.py:38 在 main() 函数体内**；✅ 仅 daily_review.py:205 正确 |
| 14 | setup_logging 不在 main() 函数体内 | **FAIL** | **sector_map_baidu.py:38** 将 setup_logging 插入 def main(): 第一行，违反日志初始化应早于业务逻辑的约定 |
| 15 | setup_logging 的 log_dir 参数有效 | **FAIL** | **proxy_pool.py:178** 和 **proxy_utils.py:138** 使用 `LOG_DIR` 但文件中未定义该变量 → 运行时 NameError |
| 16 | config.py 的 setup_logging 定义正确 | **PASS** | config.py:150–175 定义正确，force=True 覆盖已有 logger |
| 17 | 修改文件包含 `from config import setup_logging` | **PASS** | 7 个文件均包含正确的 import |

### 五、代码质量

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 18 | `logger = logging.getLogger(__name__)` 存在于模块级 | **PASS** | 所有含 setup_logging 的文件都有该行（或已有） |
| 19 | 无残留 `basicConfig()` 调用 | **PASS** | 根目录 33 个文件中 0 处 basicConfig（已全部清理） |
| 20 | LOG_DIR/LOG_PATH 在使用前已定义 | **FAIL** | proxy_pool.py 和 proxy_utils.py 使用 LOG_DIR 但未定义；其他 5 文件正确 |

### 六、完整性

| # | 检查项 | 结果 | 证据 |
|---|--------|------|------|
| 21 | 所有根目录脚本（33 个）有统一日志模式 | **FAIL** | 仅 7/33 文件有 setup_logging；26 个文件无任何日志配置变更。business- critical 脚本如 holdings_manager.py、etf_track_nav.py、minute_kline_collect.py、system_health_check.py、daily_board_report.py、daily_finance_briefing.py、backfill_etf_klines.py、backfill_index_minute.py、update_today_trades.py 等均无改动 |

---

## 严重 BUG 清单

| 文件 | 行号 | Bug 类型 | 影响 |
|------|------|---------|------|
| sector_map_baidu.py | 38 | setup_logging 在 `def main():` 体内 | 不规范，每次 main 调用重复初始化 |
| backfill_klines_baostock.py | 161–162 | setup_logging 在 `main()` 之后 | **main() 中的日志不输出到文件** |
| concept_map.py | 198–199 | 同上 | 同上 |
| daily_kline_incremental.py | 188–189 | 同上 | 同上 |
| sector_map_full.py | 277–278 | 同上 | 同上 |
| proxy_pool.py | 178 | LOG_DIR 未定义 | 运行时 NameError |
| proxy_utils.py | 138 | LOG_DIR 未定义 | 运行时 NameError |

---

## 结论

| 状态 | 数量 |
|------|------|
| PASS | 4 |
| FAIL | 15 |
| N/A | 2 |

**P2 交付未通过审计。** Coder 声称覆盖了 34 个文件、158 处 print→logger、75 处 except 分类，实际上仅有 7 处 basicConfig→setup_logging 的机械替换（且 6 处有 bug），其余承诺完全未交付。修正顺序建议：

1. 修复 6 个 setup_logging bug（调整放置顺序、补充 LOG_DIR）
2. 全量 print→logger 转换（~68 处残留，优先 holdings_manager.py/etf_track_nav.py/minute_kline_collect.py）
3. 全量 except 分类（29 bare + 12 except Exception → 具体异常类型 + logger.exception）
4. 拓展到剩余 26 个未覆盖脚本
