# AxData 能力快照

> 生成时间：2026-11-25 20:44:32 · 来源：http://127.0.0.1:8666
> 本文件由 `scripts/ops/dump_axdata_capabilities.py` 自动生成，**不要手改**。

## 怎么用这份快照

1. 先看「入库表」找有没有现成的表 —— 直接 `/v1/query` 就能查。
2. 再看「上游接口」找有没有未入库的原始能力 —— 走 `/v1/request/{interface}`。
3. **字段描述必须读**：已知口径差异（源间 vol 差 3~5%）、恒为零的列（债券指数 vol/amount）、不支持的代码，都只写在描述里，表名和样本数据都看不出来。

## 一、入库表（`/v1/query` 可查）

共 **17** 张：

- `stock_basic_exchange`
- `index_daily`
- `trade_cal`
- `daily`
- `adj_factor`
- `minute`
- `minute_live`
- `sector_member`
- `fund_nav`
- `fund_etf_dividend`
- `moneyflow`
- `daily_margin`
- `dragon_tiger_stock`
- `dragon_tiger_seat`
- `limit_board`
- `market_mood`
- `short_term_benchmark`

## 二、逐表字段与口径

### `stock_basic_exchange` — 股票列表（交易所）

分组：本地数据/股票/基础资料 · 状态：ready · 主键：`['instrument_id']` · 日期字段：`list_date`

**说明**：Stock list in official exchange interface口径.

**字段（30 个）**：

- `instrument_id` (string) · 非空
  - AxData 统一证券代码，例如 000001.SZ、600000.SH、430047.BJ。
- `symbol` (string) · 非空
  - 证券代码，不带交易所后缀，例如 000001。
- `exchange` (string) · 非空
  - 交易所代码，建议值为 SSE、SZSE、BSE。
- `exchange_tsp` (string)
  - TSP 口径的交易所代码：SH、SZ、BJ。与 `exchange` 一一对应。
- `symbol_tdx` (string)
  - 小写市场前缀 + 6 位，例如 sh600519、sz000001、bj920000。这是**格式**口径而非某个源的专属列：TDX、腾讯、新浪三家都用这一形态。A 股专用，港股（hkHSI）、期权（CON_OP_*）、期货（RB0）不适用。
- `asset_type` (string) · 非空
  - 资产类型：stock / etf / lof / reit。股票取自交易所画像，基金取自新浪基金分类。注意 reit（不动产投资信托基金，508xxx/180xxx/184xxx，87 只）不纳入价格质量校验：其流动性极差、大量分钟无成交而不生成 bar，根数天然少于股票，用常规判据审查只会产生噪声。数据本身仍在正常采集，判据见 axdata_core.instrument_type.is_quality_checked。
- `name` (string) · 非空
  - 证券简称。
- `security_full_name` (string)
  - 证券全称；没有时为空。
- `market_code` (string)
  - 市场板块代码；没有时为空。
- `market` (string)
  - 市场板块名称，例如主板、创业板、科创板、北交所。
- `industry_code` (string)
  - 行业代码；没有时为空。
- `industry` (string)
  - 行业名称；没有时为空。
- `region_code` (string)
  - 地区代码；没有时为空。
- `region` (string)
  - 地区名称；没有时为空。
- `company_code` (string)
  - 公司代码；没有时为空。
- `company_short_name` (string)
  - 公司简称；没有时为空。
- `company_full_name` (string)
  - 公司法定全称；没有时为空。
- `company_short_name_en` (string)
  - 公司英文简称；没有时为空。
- `company_full_name_en` (string)
  - 公司英文全称；没有时为空。
- `listing_status` (string) · 非空
  - AxData 上市状态，建议值 listed、delisted、suspended、unknown。
- `list_date` (string)
  - 上市日期，格式为 YYYYMMDD。
- `delist_date` (string)
  - 退市日期，格式为 YYYYMMDD；未退市为空。
- `total_share` (float64)
  - 总股本，单位：亿股；没有时为空。
- `float_share` (float64)
  - 流通股本，单位：亿股；没有时为空。
- `is_profit` (string)
  - 是否尚未盈利；没有时为空。
- `is_vie` (string)
  - 是否具有协议控制架构；没有时为空。
- `has_weighted_voting_rights` (string)
  - 是否具有表决权差异安排；没有时为空。
- `sponsor` (string)
  - 保荐机构或主办券商；没有时为空。
- `share_report_date` (string)
  - 股本数据报告日期，格式为 YYYYMMDD；没有时为空。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `index_daily` — 指数日线

分组：本地数据/指数/行情数据 · 状态：ready · 主键：`['ts_code', 'trade_date']` · 日期字段：`trade_date`

**说明**：Daily OHLCV for indices (index codes such as 000001.SH / 399001.SZ), kept separate from `daily` because indices have no adj_factor and their `vol`/`amount` are market aggregates rather than a single instrument's. NOT PROVIDED: 932000.SH (中证2000); the former csindex rows were removed and the current sources (eastmoney/fuyao/tx/tdx) cannot supply it. Consumers must treat this code as unsupported instead of an empty query. **One table also carries THS sector/concept board quotes**: rows with `index_type='sector_index'` or `'concept_index'` (codes 881xxx/884xxx and 885xxx/886xxx, `source=fuyao`) are board aggregates. They exist here so 板块/概念 do not need a second table parallel to this one.

**不支持的代码**（查这些会返回空，不是丢数）：`['932000.SH']`

**字段（17 个）**：

- `ts_code` (string) · 非空 · 别名 ['instrument_id']
  - AxData 统一指数代码，例如 000001.SH、399001.SZ。
- `trade_date` (string) · 非空 · 别名 ['trade_time']
  - 交易日期，格式为 YYYYMMDD。
- `open` (float64) · 单位 `point`
  - 开盘点位。
- `high` (float64) · 单位 `point`
  - 最高点位。
- `low` (float64) · 单位 `point`
  - 最低点位。
- `close` (float64) · 单位 `point`
  - 收盘点位。
- `pct_chg` (float64) · 单位 `percent`
  - 涨跌幅（源端提供时）。
- `vol` (float64) · 单位 `lot` · 别名 ['volume']
  - 成分股合计成交量，单位：手（1 手 = 100 股）。**各源原始单位不一致，写入前必须归一**：fuyao 直接就是手；TDX 的 `volume_lots` 实际是**万股**，需 ×100。2026-11-17 在 000001.SH / 000300.SH / 399001.SZ 上实测：TDX 值 ×100 与 fuyao 精确相等，且只有换算后 `amount / (vol × 100)` 才落在合理的每股均价区间（约 15~24 元）。东财（2026-11-18 起的指数主源）的 `vol`/`amount` 原样透传：2026-11-17 对 23 只指数实测，与 fuyao 的比值全部 1.0000。**同一指数跨年份的 `vol` 可能带 3~5% 台阶，这是已知口径差异、不是数据错误**：`index_daily` 按 eastmoney > fuyao > tx > tdx 的源优先级合并，同一只指数在 2022 年前后可能分别来自 fuyao（近 5 年）与 tx（更早年份），而各源统计的成分股范围不同。实测 `399006.SZ`（创业板指）fuyao 与 tx/tdx 的 vol 比值在 0.948~0.972 之间且逐日波动（比值不恒定即排除单位差），`close` 三方完全一致。做长周期成交量时序时须按 `source` 列分段，或只比较同一 source 内的序列。不同指数族之间不可直接比较，仅作量级参考。**债券类指数（国债/企债/公司债/信用债/可转债，共 15 只：000012/000013/000022/000061/000101/000116/000139/000832/399289/399290/399301/399302/399307/399413/399481）的 `vol` 与 `amount` 恒为 0、`vol_unit` 为空**。原因是各源对债券成交量的计价单位互不一致（fuyao 段反推 0.1 元/单位、tx 段 10 元/单位、历史段 1 元/单位，都对不上债券面值），属于**已知的无口径**，不是数据缺失；这类指数的 OHLC/close 是真实的，可正常使用。2026-11-17 按用户决定全量置零，判别集中在 `scripts/index_daily_sync.is_bond_index`。
- `amount` (float64) · 单位 `CNY`
  - 成分股合计成交额，单位：元。
- `vol_unit` (string)
  - `vol` 列的单位：`lot`（手）或 `share`（股）。A 股约定用「手」；以「股」落盘的源必须在此标明。
- `index_type` (string)
  - 指数类型（取自代码表），例如 official_index。同花顺的行业板块与概念板块行情也落在这张表里，因此**不需要**单独的板块表：`sector_index`（行业板块，881xxx/884xxx）、`concept_index`（概念板块，885xxx/886xxx），两者 `source=fuyao`。它们的 OHLC/vol/amount 是板块成分的聚合量，与官方指数不可直接比较；做跨类对比前必须先按 `index_type` 过滤。
- `name` (string)
  - 指数简称。
- `net_inflow` (float64) · 单位 `CNY`
  - 板块当日资金净流入，单位：元。只有同花顺行业资金流（KPH 源）提供的 `sector_index` 行才有值；官方指数与概念板块为 null。
- `turnover_rate` (float64) · 单位 `PERCENT`
  - 板块换手率（%）。仅板块级（KPH 源）有值。
- `sector_market_cap` (float64) · 单位 `CNY`
  - 板块成分股合计总市值，单位：元。仅板块级（KPH 源）有值。
- `amplitude` (float64)
  - 板块振幅（当日高低差与前收之比）。仅板块级（KPH 源）有值。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `trade_cal` — 交易日历

分组：本地数据/股票/基础资料 · 状态：ready · 主键：`['exchange', 'cal_date']` · 日期字段：`cal_date`

**说明**：Trading calendar by exchange.

**字段（7 个）**：

- `exchange` (string) · 非空
  - 交易所代码。
- `cal_date` (string) · 非空
  - 自然日期，格式为 YYYYMMDD。
- `is_open` (int64) · 非空
  - 是否交易日，1 表示交易日，0 表示非交易日。
- `pretrade_date` (string)
  - 上一个交易日，格式为 YYYYMMDD。
- `next_trade_date` (string)
  - 下一个交易日，格式为 YYYYMMDD；非交易日给出最近的下一个交易日。
- `note` (string)
  - 异常日历行的备注，例如深市 1991-1993 年的周六交易。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `daily` — 日线行情

分组：本地数据/股票/行情数据 · 状态：ready · 主键：`['ts_code', 'trade_date']` · 日期字段：`trade_date`

**说明**：Daily OHLCV market data.

**字段（25 个）**：

- `ts_code` (string) · 非空 · 别名 ['instrument_id']
  - AxData 统一证券代码，例如 000001.SZ。
- `trade_date` (string) · 非空 · 别名 ['trade_time']
  - 交易日期，格式为 YYYYMMDD。
- `open` (float64) · 单位 `CNY`
  - 开盘价。
- `high` (float64) · 单位 `CNY`
  - 最高价。
- `low` (float64) · 单位 `CNY`
  - 最低价。
- `close` (float64) · 单位 `CNY`
  - 收盘价。
- `pre_close` (float64) · 单位 `CNY`
  - 原始昨收价（数据源上报值）。除权日它与交易所除权参考价不同，算涨跌幅/涨跌停/振幅请用 `ref_close`，或直接用 `pct_chg`。
- `ref_close` (float64) · 单位 `CNY`
  - 除权参考价，`pct_chg` 的分母。非除权日等于原始昨收，除权日由 `close / (1 + pct_chg/100)` 反推。
- `change` (float64) · 单位 `CNY`
  - 涨跌额。
- `pct_chg` (float64) · 单位 `percent`
  - 涨跌幅。
- `vol` (float64) · 单位 `lot` · 别名 ['volume']
  - 成交量，单位：手（A 股 1 手 = 100 股）。与下游 TSP `kline_daily.volume` 同口径；以「股」上报的源须除以 100 后再写入。
- `amount` (float64) · 单位 `CNY`
  - 成交额，单位：元（lgdb 与 tdx 实测同口径）。
- `name` (string)
  - 证券简称（源端上报值）。
- `turnover` (float64) · 单位 `percent`
  - 换手率，单位：百分比数值（0.85 表示 0.85%）。
- `amplitude` (float64) · 单位 `percent`
  - 振幅，单位：百分比数值，(最高价 - 最低价) / 昨收。
- `is_st` (boolean)
  - 当日是否 ST/ST* 标记。
- `vol_ratio` (float64)
  - 量比（相对近期均量的倍数）。
- `total_share` (float64) · 单位 `share`
  - 总股本，单位：股。
- `float_share` (float64) · 单位 `share`
  - 流通股本，单位：股。
- `total_mv` (float64) · 单位 `CNY`
  - 总市值，单位：元。
- `float_mv` (float64) · 单位 `CNY`
  - 流通市值，单位：元。
- `pe_ttm` (float64)
  - 市盈率 TTM。
- `pb` (float64)
  - 市净率。
- `vol_unit` (string)
  - `vol` 列的单位：`lot`（手）或 `share`（股）。A 股约定用「手」；以「股」落盘的源必须在此标明。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `adj_factor` — 复权因子

分组：本地数据/股票/复权与股本 · 状态：ready · 主键：`['ts_code', 'trade_date']` · 日期字段：`trade_date`

**说明**：Daily adjustment factors.

**字段（4 个）**：

- `ts_code` (string) · 非空 · 别名 ['instrument_id']
  - AxData 统一证券代码，例如 000001.SZ。
- `trade_date` (string) · 非空
  - 交易日期，格式为 YYYYMMDD。
- `adj_factor` (float64) · 非空
  - 复权因子。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `minute` — 分钟线行情

分组：本地数据/股票/分钟线 · 状态：ready · 主键：`['ts_code', 'trade_date', 'minute_time']` · 日期字段：`trade_date`

**说明**：Intraday 1-minute OHLCV bars. Normally 241 bars per symbol-day (09:30, 09:31-11:30, 13:01-15:00). Exception: Beijing Stock Exchange symbols (920xxx) carry after-hours fixed-price trades at 15:01-15:30 for trade dates 2025-01-02 through 2025-10-30; rows with vol=0 there are placeholders. Also, exchange-traded funds may omit the 09:30 auction bar (240 bars instead of 241). Validation code must handle both cases instead of assuming 241 bars. 分钟线；正常每个 symbol·日 241 根。例外一：北交所（920xxx）在 2025-01-02~2025-10-30 含 15:01~15:30 （30 根）盘后固定价格交易 bar，vol=0 的是占位行。例外二：ETF/LOF 可能没有 09:30 集合竞价那一根（240 根）。校验须同时处理这两种情形，不可硬判「必须 241 根」。

**字段（11 个）**：

- `ts_code` (string) · 非空 · 别名 ['instrument_id']
  - AxData 统一证券代码，例如 000001.SZ。
- `trade_date` (string) · 非空
  - 交易日期，格式为 YYYYMMDD。
- `minute_time` (string) · 非空
  - 分钟时间，格式 HH:MM:SS。刻意不含日期，避免被主键归一化截断。
- `open` (float64) · 单位 `CNY`
  - 开盘价。
- `high` (float64) · 单位 `CNY`
  - 最高价。
- `low` (float64) · 单位 `CNY`
  - 最低价。
- `close` (float64) · 单位 `CNY`
  - 收盘价。
- `vol` (float64) · 单位 `lot` · 别名 ['volume']
  - 成交量，单位：手（A 股 1 手 = 100 股）。以「股」上报的源须除以 100 后再写入。
- `amount` (float64) · 单位 `CNY`
  - 成交额，单位：元（lgdb 与 tdx 实测同口径）。
- `vol_unit` (string)
  - `vol` 列的单位：`lot`（手）或 `share`（股）。A 股约定用「手」；以「股」落盘的源必须在此标明。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `minute_live` — 盘中分钟线（快照聚合）

分组：本地数据/股票/盘中数据 · 状态：ready · 主键：`['ts_code', 'trade_date', 'minute_time']` · 日期字段：`trade_date`

**说明**：Intraday 1-minute bars aggregated from realtime snapshots. Separate from the official `minute` table: this one is provisional, written while the market is open, and can be overwritten by official data.

**字段（12 个）**：

- `ts_code` (string) · 非空 · 别名 ['instrument_id']
  - AxData 统一证券代码，例如 000001.SZ。
- `trade_date` (string) · 非空
  - 交易日期，格式为 YYYYMMDD。
- `minute_time` (string) · 非空
  - 分钟时间，格式 HH:MM:SS。
- `open` (float64) · 单位 `CNY`
  - 开盘价。
- `high` (float64) · 单位 `CNY`
  - 最高价。
- `low` (float64) · 单位 `CNY`
  - 最低价。
- `close` (float64) · 单位 `CNY`
  - 收盘价。
- `vol` (float64) · 单位 `lot` · 别名 ['volume']
  - 成交量，单位：手。
- `amount` (float64) · 单位 `CNY`
  - 成交额，单位：元。
- `vol_unit` (string)
  - `vol` 列的单位：`lot`（手）或 `share`（股）。A 股约定用「手」；以「股」落盘的源必须在此标明。
- `quote_ts` (int64)
  - 构成该分钟根的最后一笔源端快照时间，Unix 毫秒。读取方可据此判断新鲜度，不必从 minute_time 反推。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `sector_member` — 板块成分

分组：本地数据/股票/板块与概念 · 状态：ready · 主键：`['sector_code', 'member_code']`

**说明**：Sector / concept membership snapshots.

**字段（8 个）**：

- `sector_code` (string) · 非空
  - 板块代码，例如 309265.TI。
- `sector_name` (string)
  - 板块名称。
- `member_code` (string) · 非空
  - 成分股代码，不带交易所后缀。
- `sector_type` (string)
  - 板块类型，例如概念、行业。
- `sector_group` (string)
  - 上游分组标签。
- `category` (string)
  - 上游分类标签。
- `sector_source` (string)
  - 板块分类口径来源，例如 ths（同花顺）、sw（申万）。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `fund_nav` — 基金净值

分组：本地数据/基金/净值 · 状态：ready · 主键：`['code', 'date']` · 日期字段：`date`

**说明**：Fund unit and accumulated NAV by fund code and date.

**字段（6 个）**：

- `code` (string) · 非空
  - 基金代码，不带交易所后缀，例如 510050。
- `date` (string) · 非空
  - 净值日期，格式 YYYYMMDD。
- `nav` (float64) · 单位 `CNY`
  - 单位净值，单位：元。
- `acc_nav` (float64) · 单位 `CNY`
  - 累计净值，单位：元。
- `created_at` (string)
  - 本地写入时间。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `fund_etf_dividend` — 基金除权事件

分组：本地数据/基金/除权事件 · 状态：ready · 主键：`['instrument_id', 'dividend_date']` · 日期字段：`dividend_date`

**说明**：Per-event ETF/LOF cumulative dividend and share-conversion state, decoded from Sina hfq.js. Each row is one ex-rights event, not a daily series: `accumulated_dividend` and `accumulated_split` are running totals, so an event's own cash dividend is the difference against the previous row.

**字段（10 个）**：

- `instrument_id` (string) · 非空
  - AxData 统一基金代码，例如 510050.SH。
- `fund_code` (string)
  - 六位基金代码，不带交易所后缀。
- `sina_symbol` (string)
  - 新浪带市场前缀代码，例如 sh510050。
- `exchange` (string)
  - 交易所代码：SSE、SZSE、BSE。
- `dividend_date` (string) · 非空
  - 除权日，格式 YYYYMMDD。
- `accumulated_dividend` (float64) · 单位 `CNY`
  - 截至该事件的累计单位分红（新浪 `u`）。是累计值，不是本次分红额。
- `accumulated_split` (float64)
  - 截至该事件的累计份额折算倍数（新浪 `s`）。价格按 `前收 × s_前 / s_当` 缩放：0.5 = 2:1 拆分，3.0 = 3:1 合并。新浪恒定下发该字段，缺失只可能是没读到，不代表没有折算。
- `adj_factor` (float64)
  - 新浪 `f` 后复权因子。实测 ETF 恒为 1（213 事件 / 38 只样本），对基金无信息量；保留该列是为了将来若真不为 1 能被看见，而不是被丢掉。
- `created_at` (string)
  - 本地写入时间。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `moneyflow` — 个股资金流

分组：本地数据/股票/资金流向 · 状态：ready · 主键：`['instrument_id', 'trade_date']` · 日期字段：`trade_date`

**说明**：Per-stock daily money flow (net amounts and ratios).

**字段（17 个）**：

- `instrument_id` (string) · 非空
  - AxData 统一证券代码，例如 600519.SH。
- `symbol` (string)
  - 六位证券代码。
- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `main_net` (float64) · 单位 `CNY`
  - 主力净流入额，单位：元。
- `jumbo_net` (float64) · 单位 `CNY`
  - 超大单净流入额，单位：元。
- `big_net` (float64) · 单位 `CNY`
  - 大单净流入额，单位：元。
- `mid_net` (float64) · 单位 `CNY`
  - 中单净流入额，单位：元。
- `small_net` (float64) · 单位 `CNY`
  - 小单净流入额，单位：元。
- `main_net_pct` (float64) · 单位 `percent`
  - 主力净占比，百分比数值。
- `jumbo_net_pct` (float64) · 单位 `percent`
  - 超大单净占比，百分比数值。
- `big_net_pct` (float64) · 单位 `percent`
  - 大单净占比，百分比数值。
- `mid_net_pct` (float64) · 单位 `percent`
  - 中单净占比，百分比数值。
- `small_net_pct` (float64) · 单位 `percent`
  - 小单净占比，百分比数值。
- `close` (float64) · 单位 `CNY`
  - 收盘价，单位：元。
- `change_pct` (float64) · 单位 `percent`
  - 涨跌幅，百分比数值。
- `amount_unit` (string)
  - 金额单位，固定为 CNY。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `daily_margin` — 每日两融

分组：本地数据/市场/两融 · 状态：ready · 主键：`['trade_date', 'instrument_id']` · 日期字段：`trade_date`

**说明**：Daily margin-trading (融资融券) rows. ONE table holds TWO row kinds, told apart by the `instrument_id` value: rows with `instrument_id == 'MARKET'` are the whole-market totals published by Eastmoney's market report; every other row is a per-security detail row. The market row is the direct replacement for the LGDB `每日两融` table, whose `total_balance` is this table's `total_balance` on the `MARKET` row. NOTE: the market report publishes no exchange split, so SSE/SZSE numbers must be summed from the per-security rows grouped by `exchange`; the per-security feed also covers the Beijing Stock Exchange, which the market row includes but cannot separate. RECONCILIATION (measured 2026-11-19): summing detail rows reproduces the market row's `margin_buy_amount`, `short_balance`, and volume fields exactly, but `margin_balance` falls short by ~178.7亿 (0.8%) — frozen financing balances on securities no longer listed in the detail feed, not a data defect. Use the market row for totals and detail rows only for cross-sections. Amounts are yuan; securities-lending `*_volume` fields are shares.

**字段（20 个）**：

- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `instrument_id` (string) · 非空
  - AxData 统一证券代码；**市场合计行固定为 `MARKET`**，其余为个股/基金代码。
- `symbol` (string)
  - 六位证券代码；市场合计行为空。
- `exchange` (string)
  - 交易所代码 SSE/SZSE/BSE；市场合计行为空。
- `name` (string)
  - 证券简称；市场合计行为空。
- `market` (string)
  - 交易市场标签；市场合计行为空。
- `close_price` (float64) · 单位 `CNY`
  - 收盘价，单位：元；市场合计行为空。
- `change_pct` (float64) · 单位 `percent`
  - 涨跌幅，百分比数值；市场合计行为空。
- `margin_balance` (float64) · 单位 `CNY`
  - 融资余额，单位：元。
- `margin_buy_amount` (float64) · 单位 `CNY`
  - 融资买入额，单位：元。
- `margin_repay_amount` (float64) · 单位 `CNY`
  - 融资偿还额，单位：元。
- `margin_net_buy_amount` (float64) · 单位 `CNY`
  - 融资净买入额，单位：元。
- `short_balance` (float64) · 单位 `CNY`
  - 融券余额，单位：元。
- `short_volume` (float64) · 单位 `share`
  - 融券余量，单位：股；仅市场合计行有。
- `short_sell_volume` (float64) · 单位 `share`
  - 融券卖出量，单位：股。
- `short_repay_volume` (float64) · 单位 `share`
  - 融券偿还量，单位：股。
- `short_net_sell_volume` (float64) · 单位 `share`
  - 融券净卖出量，单位：股。
- `total_balance` (float64) · 单位 `CNY`
  - 融资融券余额，单位：元；市场合计行即原 LGDB `每日两融` 的 `total_balance`。
- `market_value` (float64) · 单位 `CNY`
  - 总市值，单位：元；仅市场合计行有（两融标的总市值）。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `dragon_tiger_stock` — 龙虎榜个股

分组：本地数据/股票/龙虎榜 · 状态：ready · 主键：`['trade_date', 'board_type', 'instrument_id', 'range_days']` · 日期字段：`trade_date`

**说明**：Dragon-tiger list stock rows, one row per board/type/range.

**字段（20 个）**：

- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `board_type` (string) · 非空
  - 榜单类型：all、org、hot_money。
- `instrument_id` (string) · 非空
  - AxData 统一证券代码。
- `symbol` (string)
  - 六位证券代码。
- `name` (string)
  - 证券简称。
- `change` (float64)
  - 涨跌幅，小数形式（0.05 = 5%）。
- `change_pct` (float64) · 单位 `percent`
  - 涨跌幅，百分比数值。
- `net_value` (float64) · 单位 `CNY`
  - 净买入金额，单位：元。
- `net_rate` (float64)
  - 净买占比，小数形式。
- `buy_value` (float64) · 单位 `CNY`
  - 买入金额，单位：元。
- `sell_value` (float64) · 单位 `CNY`
  - 卖出金额，单位：元。
- `hot_rank` (int64)
  - 人气排名。
- `limit_reason` (string)
  - 涨停原因。
- `range_days` (int64)
  - 上榜区间天数：1 当日榜、3 三日榜。
- `org_net_value` (float64) · 单位 `CNY`
  - 机构净买入额，单位：元。
- `org_net_rate` (float64)
  - 机构净买占比，小数形式。
- `org_buy_num` (int64)
  - 机构买入席位数。
- `org_sell_num` (int64)
  - 机构卖出席位数。
- `concepts` (string)
  - 概念标签，多个以分号分隔。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `dragon_tiger_seat` — 龙虎榜游资席位

分组：本地数据/股票/龙虎榜 · 状态：ready · 主键：`['trade_date', 'seat_name', 'instrument_id']` · 日期字段：`trade_date`

**说明**：Dragon-tiger hot-money seat rows and their per-stock net buys.

**字段（16 个）**：

- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `seat_name` (string) · 非空
  - 游资席位名称。
- `instrument_id` (string) · 非空
  - AxData 统一证券代码。
- `symbol` (string)
  - 六位证券代码。
- `name` (string)
  - 证券简称。
- `seat_buying` (float64) · 单位 `CNY`
  - 席位合计净买入额，单位：元。
- `hot_money_item_net_value` (float64) · 单位 `CNY`
  - 该席位在该股的净买入额，单位：元。
- `net_value` (float64) · 单位 `CNY`
  - 个股净买入额，单位：元。
- `change` (float64)
  - 涨跌幅，小数形式。
- `change_pct` (float64) · 单位 `percent`
  - 涨跌幅，百分比数值。
- `buy_value` (float64) · 单位 `CNY`
  - 买入金额，单位：元。
- `sell_value` (float64) · 单位 `CNY`
  - 卖出金额，单位：元。
- `hot_rank` (int64)
  - 人气排名。
- `range_days` (int64)
  - 上榜区间天数。
- `concepts` (string)
  - 概念标签，多个以分号分隔。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `limit_board` — 涨跌停板明细

分组：本地数据/股票/短线数据 · 状态：ready · 主键：`['trade_date', 'instrument_id', 'limit_type']` · 日期字段：`trade_date`

**说明**：Limit-up, limit-down, and broken-board detail rows.

**字段（16 个）**：

- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `instrument_id` (string) · 非空
  - AxData 统一证券代码。
- `symbol` (string)
  - 六位证券代码。
- `name` (string)
  - 证券简称。
- `limit_type` (string) · 非空
  - 类型：limit_up 涨停、limit_down 跌停、broken 炸板。
- `limit_reason` (string)
  - 涨停/跌停原因。
- `limit_reason_extra` (string)
  - 原因补充。
- `industry` (string)
  - 所属行业/板块。
- `seal_amount` (float64) · 单位 `CNY`
  - 封单额，单位：元。
- `limit_time` (string)
  - 首次封板时间。
- `broken_count` (int64)
  - 炸板/开板次数。
- `board_level` (int64)
  - 连板数。
- `highest_board_level` (int64)
  - 最高板。
- `consecutive_limit_days` (int64)
  - 连续涨停天数。
- `success_rate` (float64)
  - 成功率。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `market_mood` — 市场情绪

分组：本地数据/市场/情绪 · 状态：ready · 主键：`['date']` · 日期字段：`date`

**说明**：Whole-market advance/decline, limit counts, turnover, and hot themes.

**字段（15 个）**：

- `date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `up` (int64)
  - 上涨家数。
- `down` (int64)
  - 下跌家数。
- `limit_up` (int64)
  - 涨停家数。
- `limit_down` (int64)
  - 跌停家数。
- `broken` (int64)
  - 炸板家数。
- `amount` (float64) · 单位 `CNY`
  - 全市成交额，单位：元。
- `amount_alt` (float64) · 单位 `CNY`
  - 备用成交额口径，单位：元。
- `hot1` (string)
  - 最热概念 1。
- `hot1_count` (int64)
  - 最热概念 1 涨停家数。
- `hot2` (string)
  - 最热概念 2。
- `hot2_count` (int64)
  - 最热概念 2 涨停家数。
- `hot3` (string)
  - 最热概念 3。
- `hot3_count` (int64)
  - 最热概念 3 涨停家数。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

### `short_term_benchmark` — 短线风向标

分组：本地数据/股票/短线数据 · 状态：ready · 主键：`['trade_date', 'instrument_id']` · 日期字段：`trade_date`

**说明**：Short-term auction benchmark list with optional next-day returns.

**字段（10 个）**：

- `trade_date` (string) · 非空
  - 交易日期，格式 YYYYMMDD。
- `instrument_id` (string) · 非空
  - AxData 统一证券代码。
- `symbol` (string)
  - 六位证券代码。
- `name` (string)
  - 证券简称。
- `auction_pct` (float64) · 单位 `percent`
  - 竞价涨跌幅，百分比数值。
- `tags` (string)
  - 概念标签，多个以分号分隔。
- `day0_oc` (float64)
  - 当日开盘买→收盘卖收益，小数形式。
- `day0_pct` (float64)
  - 当日全天涨跌幅，小数形式。
- `d1_pct` (float64)
  - 次日收盘→收盘收益，小数形式。
- `source` (string)
  - 该行数据的上游来源，例如 lgdb、tdx、exchange、tencent、eastmoney。按行记录，混源写入时可追溯每行来自哪个源。

## 三、上游接口（`/v1/request/{interface_name}`，未入库的原始能力）

共 **289** 个。已入库的表只是其中一小部分。

### ESG（5 个）

- `stock_esg_hz_sina` — 新浪华证 ESG 评分（新浪财经）
- `stock_esg_msci_sina` — 新浪 MSCI ESG 评分（新浪财经）
- `stock_esg_rate_sina` — 新浪 ESG 评级数据（新浪财经）
- `stock_esg_rft_sina` — 新浪路孚特 ESG 评分（新浪财经）
- `stock_esg_zd_sina` — 新浪秩鼎 ESG 评分（新浪财经）

### F10数据（32 个）

- `concept_constituent_comparison_tdx` — 题材内对比（通达信）
- `concept_control_ranking_tdx` — 控盘榜单（通达信）
- `concept_control_series_tdx` — 主力控盘序列（通达信）
- `stock_analyst_rating_tdx` — 机构评级与目标价（通达信）
- `stock_business_composition_tdx` — 主营构成（通达信）
- `stock_chip_distribution_tdx` — 筹码分布（通达信）
- `stock_company_profile_tdx` — 公司概况（通达信）
- `stock_disclosure_feed_tdx` — 新闻公告路演（通达信）
- `stock_dividend_history_tdx` — 分红历史（通达信）
- `stock_dividend_metrics_tdx` — 分红指标（通达信）
- `stock_equity_financing_events_tdx` — 融资事件（通达信）
- `stock_event_drivers_tdx` — 历史事件关联（通达信）
- `stock_financial_diagnosis_tdx` — 财务诊断（通达信）
- `stock_financial_statement_tdx` — 资产负债表（仅非金融股）（通达信）
- `stock_forecast_consensus_tdx` — 盈利预测（通达信）
- `stock_governance_guarantees_tdx` — 担保明细（通达信）
- `stock_index_constituent_changes_tdx` — 指数调入调出（通达信）
- `stock_institution_holding_tdx` — 机构持仓（通达信）
- `stock_ipo_listing_profile_tdx` — 发行上市资料（通达信）
- `stock_margin_trading_tdx` — 融资融券（通达信）
- `stock_market_rankings_tdx` — 排名明细（通达信）
- `stock_northbound_holding_tdx` — 沪深股通持股（通达信）
- `stock_private_placement_allocations_tdx` — 增发获配明细（通达信）
- `stock_regulatory_actions_tdx` — 监管措施（通达信）
- `stock_research_reports_tdx` — 研报列表（通达信）
- `stock_return_calendar_tdx` — 月度年度涨跌幅（通达信）
- `stock_score_summary_tdx` — 综合评分（通达信）
- `stock_shareholder_change_plans_tdx` — 股东增减持（通达信）
- `stock_valuation_band_tdx` — PE/PB估值通道（通达信）
- `stock_valuation_metrics_tdx` — 估值表（通达信）
- `stock_valuation_series_tdx` — 单指标估值序列（通达信）
- `stock_violation_cases_tdx` — 违规处理（通达信）

### 互动易（2 个）

- `stock_irm_ans_cninfo` — 互动易回答详情（巨潮）
- `stock_irm_cninfo` — 互动易提问（巨潮）

### 交易日历（1 个）

- `tool_trade_date_hist_sina` — 新浪交易日历（新浪财经）

### 交易行为（1 个）

- `stock_moneyflow_lgdb` — 个股资金流（LGDB）（LGDB（stockdb））

### 估值数据（1 个）

- `stock_valuations_fuyao` — A股估值快照（同花顺）（同花顺）

### 债券报表（5 个）

- `bond_corporate_issue_cninfo` — 企业债发行（巨潮）
- `bond_cov_issue_cninfo` — 可转债发行（巨潮）
- `bond_cov_stock_issue_cninfo` — 可转债转股（巨潮）
- `bond_local_government_issue_cninfo` — 地方债发行（巨潮）
- `bond_treasure_issue_cninfo` — 国债发行（巨潮）

### 债券收益率（2 个）

- `bond_gb_us_sina` — 新浪美国国债收益率（新浪财经）
- `bond_gb_zh_sina` — 新浪中国国债收益率（新浪财经）

### 债券数据（3 个）

- `bond_codes_tdx` — 债券列表（通达信扩展行情）
- `bond_kline_tdx` — 债券K线（通达信扩展行情）
- `bond_realtime_snapshot_tdx` — 债券实时快照（通达信扩展行情）

### 公司治理（3 个）

- `stock_cg_equity_mortgage_cninfo` — 股权质押（巨潮）
- `stock_cg_guarantee_cninfo` — 对外担保（巨潮）
- `stock_cg_lawsuit_cninfo` — 公司诉讼（巨潮）

### 公司资料（1 个）

- `stock_profile_cninfo` — 公司概况（巨潮）

### 公告数据（4 个）

- `cninfo_announcement_detail` — 公告PDF元信息（巨潮）
- `cninfo_announcements` — 公告列表（巨潮）
- `stock_zh_a_disclosure_relation_cninfo` — 预约披露调研公告（巨潮）
- `stock_zh_a_disclosure_report_cninfo` — 信息披露公告（巨潮）

### 分红融资（1 个）

- `stock_dividend_cninfo` — 历史分红（巨潮）

### 分钟行情（1 个）

- `stock_kline_minute_lgdb` — 股票分钟K（LGDB）（LGDB（stockdb））

### 历史行情（5 个）

- `get_tx_start_year` — 腾讯历史起始日期（腾讯财经）
- `stock_adj_factor_fuyao` — A股除权除息事件（同花顺）（同花顺）
- `stock_kline_daily_fuyao` — A股历史日线（同花顺）（同花顺）
- `stock_kline_daily_lgdb` — 股票日K（LGDB）（LGDB（stockdb））
- `stock_zh_a_hist_tx` — A股历史日线（腾讯财经）

### 发行分配（1 个）

- `stock_restricted_release_queue_sina` — 新浪限售解禁批次（新浪财经）

### 可转债（2 个）

- `bond_cb_profile_sina` — 新浪可转债详情资料（新浪财经）
- `bond_cb_summary_sina` — 新浪可转债债券概况（新浪财经）

### 基础数据（17 个）

- `etf_codes_tdx` — ETF列表（通达信）
- `index_codes_tdx` — 指数列表（通达信）
- `stock_basic_info_exchange` — 股票基础信息（交易所）
- `stock_capital_changes_tdx` — 股本变迁（通达信）
- `stock_codes_lgdb` — 证券代码全集（LGDB）（LGDB（stockdb））
- `stock_codes_tdx` — 最新股票列表（通达信）
- `stock_daily_price_limit_tdx` — 涨跌停价格（通达信）
- `stock_daily_share_tdx` — 每日股本（盘前）（通达信）
- `stock_delisted_lgdb` — 退市证券列表（LGDB）（LGDB（stockdb））
- `stock_historical_list_exchange` — 历史股票列表（交易所）
- `stock_st_list_tdx` — 最新ST股票列表（通达信）
- `stock_suspensions_tdx` — 最新停牌列表（通达信）
- `stock_ticker_list_fuyao` — 标的代码表（同花顺）（同花顺）
- `stock_trade_calendar_exchange` — 交易日历（交易所）
- `stock_trade_calendar_fuyao` — A股交易日历（同花顺）（同花顺）
- `tdx_ext_instruments_tdx` — 扩展品种列表（通达信扩展行情）
- `tdx_ext_markets_tdx` — 扩展市场列表（通达信扩展行情）

### 基金报表（3 个）

- `fund_report_asset_allocation_cninfo` — 基金资产配置（巨潮）
- `fund_report_industry_allocation_cninfo` — 基金行业配置（巨潮）
- `fund_report_stock_cninfo` — 基金重仓股（巨潮）

### 基金数据（7 个）

- `eastmoney_fund_list` — 基金代码列表（东方财富）
- `eastmoney_fund_nav` — 基金历史净值（东方财富）
- `eastmoney_fund_profile` — 基金基本信息（东方财富）
- `etf_kline_daily_fuyao` — ETF历史日线（同花顺）（同花顺）
- `fund_codes_tdx` — 基金列表（通达信扩展行情）
- `fund_nav_series_tdx` — 基金净值走势（通达信扩展行情）
- `fund_nav_tdx` — 基金净值（通达信扩展行情）

### 基金行情（3 个）

- `fund_etf_category_sina` — 基金分类行情（新浪财经）
- `fund_etf_dividend_sina` — ETF 累计分红（新浪财经）
- `fund_etf_hist_sina` — 新浪 ETF 日行情（新浪财经）

### 基金规模（3 个）

- `fund_scale_close_sina` — 新浪封闭式基金规模（新浪财经）
- `fund_scale_open_sina` — 新浪开放式基金规模（新浪财经）
- `fund_scale_structured_sina` — 新浪分级子基金规模（新浪财经）

### 复权数据（1 个）

- `stock_adj_factor_lgdb` — 复权因子（LGDB）（LGDB（stockdb））

### 复盘数据（3 个）

- `kph_limit_ladder` — 涨停天梯（开盘红）
- `kph_limit_resumption_history` — 历史涨停复盘（开盘红）
- `kph_market_review_events` — 盘面梳理事件（开盘红）

### 外汇（1 个）

- `currency_boc_sina` — 新浪中行外汇牌价（新浪财经）

### 外汇数据（7 个）

- `fx_codes_tdx` — 外汇品种列表（通达信扩展行情）
- `fx_intraday_history_tdx` — 外汇历史分时（通达信扩展行情）
- `fx_intraday_today_tdx` — 外汇当日分时（通达信扩展行情）
- `fx_kline_tdx` — 外汇K线（通达信扩展行情）
- `fx_realtime_snapshot_tdx` — 外汇实时快照（通达信扩展行情）
- `fx_trades_history_tdx` — 外汇历史逐笔（通达信扩展行情）
- `fx_trades_today_tdx` — 外汇当日逐笔（通达信扩展行情）

### 宏观数据（3 个）

- `macro_indicator_series_tdx` — 宏观指标序列（通达信扩展行情）
- `macro_indicator_snapshot_tdx` — 宏观指标快照（通达信扩展行情）
- `macro_indicators_tdx` — 宏观指标列表（通达信扩展行情）

### 实时数据（12 个）

- `cls_stock_timeline` — 个股分时（财联社）
- `eastmoney_stock_realtime_snapshot` — A股实时行情快照（东方财富）
- `etf_realtime_rank_tdx` — ETF实时榜单（通达信）
- `etf_realtime_snapshot_tdx` — ETF实时快照（通达信）
- `index_quote_refresh_tdx` — 指数实时增量行情（通达信）
- `index_realtime_rank_tdx` — 指数实时榜单（通达信）
- `index_realtime_snapshot_tdx` — 指数实时快照（通达信）
- `stock_intraday_buy_sell_strength_tdx` — 买卖力道（通达信）
- `stock_intraday_volume_comparison_tdx` — 成交对比（通达信）
- `stock_order_book_tdx` — 五档盘口（通达信）
- `stock_realtime_rank_tdx` — 实时榜单（通达信）
- `stock_realtime_snapshot_tdx` — 实时快照（通达信）

### 实时行情（1 个）

- `stock_realtime_snapshot_fuyao` — A股行情快照（同花顺）（同花顺）

### 情绪数据（2 个）

- `cls_market_emotion` — 市场情绪（财联社）
- `kph_market_emotion` — 市场情绪（开盘红）

### 指数数据（7 个）

- `eastmoney_index_daily_hist` — 指数历史日线（东方财富）（东方财富）
- `eastmoney_market_index_realtime` — 大盘指数实时行情（东方财富）
- `index_kline_daily_fuyao` — 指数历史日线（同花顺）（同花顺）
- `stock_hk_index_daily_sina` — 新浪港股指数日行情（新浪财经）
- `stock_hk_index_spot_sina` — 新浪港股指数实时行情（新浪财经）
- `stock_zh_index_daily_tx` — 指数历史日线（腾讯财经）
- `stock_zh_index_spot_sina` — A 股指数实时行情（新浪财经）

### 指数行情（3 个）

- `index_global_hist_sina` — 全球指数历史行情（新浪财经）
- `index_stock_cons_sina` — 指数成份股（新浪财经）
- `index_us_stock_sina` — 新浪美股指数日行情（新浪财经）

### 新股数据（3 个）

- `stock_ipo_summary_cninfo` — 上市相关（巨潮）
- `stock_new_gh_cninfo` — 新股过会（巨潮）
- `stock_new_ipo_cninfo` — 新股发行（巨潮）

### 期权（12 个）

- `option_cffex_hs300_daily_sina` — 新浪中金所沪深300期权日线（新浪财经）
- `option_cffex_hs300_list_sina` — 新浪中金所沪深300期权合约列表（新浪财经）
- `option_cffex_hs300_spot_sina` — 新浪中金所沪深300期权实时（新浪财经）
- `option_cffex_sz50_daily_sina` — 新浪中金所上证50期权日线（新浪财经）
- `option_cffex_sz50_list_sina` — 新浪中金所上证50期权合约列表（新浪财经）
- `option_cffex_sz50_spot_sina` — 新浪中金所上证50期权实时（新浪财经）
- `option_cffex_zz1000_daily_sina` — 新浪中金所中证1000期权日线（新浪财经）
- `option_cffex_zz1000_list_sina` — 新浪中金所中证1000期权合约列表（新浪财经）
- `option_cffex_zz1000_spot_sina` — 新浪中金所中证1000期权实时（新浪财经）
- `option_commodity_contract_sina` — 新浪商品期权品种列表（新浪财经）
- `option_commodity_contract_table_sina` — 新浪商品期权合约月份列表（新浪财经）
- `option_commodity_hist_sina` — 新浪商品期权历史日线（新浪财经）

### 期权数据（6 个）

- `option_chain_tdx` — 期权T型报价（通达信扩展行情）
- `option_contracts_tdx` — 期权合约列表（通达信扩展行情）
- `option_intraday_history_tdx` — 期权历史分时（通达信扩展行情）
- `option_intraday_today_tdx` — 期权当日分时（通达信扩展行情）
- `option_kline_tdx` — 期权K线（通达信扩展行情）
- `option_realtime_snapshot_tdx` — 期权实时快照（通达信扩展行情）

### 期权行情（9 个）

- `option_finance_minute_sina` — 新浪金融期权分钟行情（新浪财经）
- `option_sse_codes_sina` — 上交所期权代码发现（新浪财经）
- `option_sse_daily_sina` — 上交所期权日线（新浪财经）
- `option_sse_expire_day_sina` — 上交所期权到期日（新浪财经）
- `option_sse_greeks_sina` — 上交所期权 Greeks（新浪财经）
- `option_sse_list_sina` — 上交所期权到期月份列表（新浪财经）
- `option_sse_minute_sina` — 上交所期权分钟行情（新浪财经）
- `option_sse_spot_price_sina` — 上交所期权实时行情（新浪财经）
- `option_sse_underlying_spot_price_sina` — 上交所期权标的实时行情（新浪财经）

### 期货数据（7 个）

- `futures_contracts_tdx` — 期货合约列表（通达信扩展行情）
- `futures_intraday_history_tdx` — 期货历史分时（通达信扩展行情）
- `futures_intraday_today_tdx` — 期货当日分时（通达信扩展行情）
- `futures_kline_tdx` — 期货K线（通达信扩展行情）
- `futures_realtime_snapshot_tdx` — 期货实时快照（通达信扩展行情）
- `futures_trades_history_tdx` — 期货历史逐笔（通达信扩展行情）
- `futures_trades_today_tdx` — 期货当日逐笔（通达信扩展行情）

### 期货行情（6 个）

- `futures_display_main_sina` — 新浪期货主力连续展示（新浪财经）
- `futures_hold_pos_sina` — 新浪期货成交持仓排名（新浪财经）
- `futures_main_sina` — 新浪期货主力连续日线（新浪财经）
- `futures_zh_daily_sina` — 新浪中国期货日线（新浪财经）
- `futures_zh_minute_sina` — 新浪中国期货分钟线（新浪财经）
- `rv_from_futures_zh_minute_sina` — 新浪中国期货分钟实现波动（新浪财经）

### 板块数据（13 个）

- `cls_sector_heat` — 板块热度排行（财联社）
- `cls_sector_industry` — 行业板块实时行情（财联社）
- `cls_sector_popular_stocks` — 板块热门股（财联社）
- `cls_sector_rotation` — 板块轮动（财联社）
- `eastmoney_sector_constituents` — 板块成分股（东方财富）
- `eastmoney_sector_realtime` — 板块实时行情（东方财富）
- `eastmoney_stock_sector_belong` — 个股所属板块（东方财富）
- `kph_sector_constituents_history` — 历史板块成分股（开盘红）
- `kph_sector_ranking` — 板块排行（开盘红）
- `sector_member_lgdb` — 板块成分（LGDB）（LGDB（stockdb））
- `ths_index_catalog_fuyao` — 同花顺行业/概念板块目录（同花顺）
- `ths_index_constituents_fuyao` — 同花顺板块成分股（同花顺）
- `ths_sector_members_fuyao` — 同花顺板块成分长表（同花顺）

### 特色数据（4 个）

- `stock_dragon_tiger_detail_fuyao` — A股龙虎榜席位明细（同花顺）（同花顺）
- `stock_dragon_tiger_fuyao` — A股龙虎榜（同花顺）（同花顺）
- `stock_limit_up_pool_fuyao` — 涨停股票池（同花顺）（同花顺）
- `stock_short_term_benchmark_fuyao` — 短线风向标（同花顺）（同花顺）

### 短线数据（16 个）

- `cls_limit_up_pool` — 涨停池含原因（财联社）
- `concept_capital_flow_tdx` — 题材资金走势（通达信）
- `concept_constituents_tdx` — 板块成分股（通达信）
- `concept_related_boards_tdx` — 相关板块（通达信）
- `eastmoney_limit_down_pool` — 跌停池（东方财富）
- `eastmoney_limit_up_pool` — 涨停池（东方财富）
- `eastmoney_stock_change_detail` — 个股盘口异动明细（东方财富）
- `eastmoney_stock_changes` — 盘口异动列表（东方财富）
- `eastmoney_yesterday_limit_up_pool` — 昨日涨停今日表现（东方财富）
- `kph_limit_down_history` — 历史跌停股（开盘红）
- `kph_limit_up_history` — 历史涨停股（开盘红）
- `kph_wind_vane_history` — 历史风向标（开盘红）
- `stock_limit_ladder_tdx` — 连板天梯（通达信）
- `stock_shortline_indicators_tdx` — 短线指标（通达信）
- `stock_theme_strength_rank_tdx` — 题材强度排行（通达信）
- `stock_topic_exposure_tdx` — 个股题材（通达信）

### 研报数据（1 个）

- `eastmoney_research_reports` — 个股研报列表（东方财富）

### 竞价数据（5 个）

- `etf_auction_process_tdx` — ETF竞价明细（通达信）
- `etf_auction_result_tdx` — ETF竞价结果（通达信）
- `stock_auction_process_tdx` — 竞价明细（通达信）
- `stock_auction_result_history_tdx` — 历史竞价结果（通达信）
- `stock_auction_result_tdx` — 竞价结果（通达信）

### 股本股东（6 个）

- `stock_allotment_cninfo` — 配股实施方案（巨潮）
- `stock_hold_change_cninfo` — 股本变动（巨潮）
- `stock_hold_control_cninfo` — 实际控制人持股变动（巨潮）
- `stock_hold_management_detail_cninfo` — 高管持股变动明细（巨潮）
- `stock_hold_num_cninfo` — 股东人数及持股集中度（巨潮）
- `stock_share_change_cninfo` — 公司股本变动（巨潮）

### 股票分类（1 个）

- `stock_classify_sina` — 新浪股票分类成份（新浪财经）

### 股票行情（1 个）

- `stock_intraday_sina` — 新浪 A 股逐笔分时成交（新浪财经）

### 融资融券数据（2 个）

- `eastmoney_margin_market_history` — 融资融券市场历史（东方财富）
- `eastmoney_margin_trading` — 融资融券明细（东方财富）

### 行业数据（3 个）

- `stock_industry_category_cninfo` — 行业分类数据（巨潮）
- `stock_industry_change_cninfo` — 行业归属变动（巨潮）
- `stock_industry_pe_ratio_cninfo` — 行业市盈率（巨潮）

### 行情数据（27 个）

- `cls_stock_kline` — 个股K线（财联社）
- `etf_intraday_history_tdx` — ETF历史分时（通达信）
- `etf_intraday_today_tdx` — ETF当日分时（通达信）
- `etf_kline_tdx` — ETFK线（通达信）
- `etf_trades_history_tdx` — ETF历史成交明细（通达信）
- `etf_trades_today_tdx` — ETF当日成交明细（通达信）
- `index_intraday_history_tdx` — 指数历史分时（通达信）
- `index_intraday_today_tdx` — 指数当日分时（通达信）
- `index_kline_tdx` — 指数K线（通达信）
- `stock_adj_factor_tdx` — 复权因子（通达信）
- `stock_intraday_history_tdx` — 历史分时（通达信）
- `stock_intraday_recent_history_tdx` — 近期历史分时（通达信）
- `stock_intraday_today_tdx` — 当日分时（通达信）
- `stock_kline_daily_tdx` — 日K线（通达信）
- `stock_kline_minute_tdx` — 分钟K线（通达信）
- `stock_kline_monthly_tdx` — 月K线（通达信）
- `stock_kline_nday_tdx` — 自定义日K线（通达信）
- `stock_kline_nminute_tdx` — 自定义分钟K线（通达信）
- `stock_kline_quarterly_tdx` — 季K线（通达信）
- `stock_kline_second_tdx` — 秒K线（通达信）
- `stock_kline_weekly_tdx` — 周K线（通达信）
- `stock_kline_yearly_tdx` — 年K线（通达信）
- `stock_minute_tx` — A股分钟K线（腾讯财经）
- `stock_trades_history_tdx` — 历史成交明细（通达信）
- `stock_trades_today_tdx` — 当日成交明细（通达信）
- `stock_zh_a_spot_tx` — A股实时行情列表（腾讯财经）
- `tencent_realtime_snapshot` — 实时快照（腾讯财经）

### 评级预测（1 个）

- `stock_rank_forecast_cninfo` — 投资评级（巨潮）

### 财务报表（1 个）

- `stock_financial_report_sina` — 新浪 JSON 财务报表（新浪财经）

### 财务数据（9 个）

- `stock_balance_summary_tdx` — 资产负债摘要（通达信）
- `stock_finance_profile_tdx` — 财务资料标签（通达信）
- `stock_finance_summary_tdx` — 财务基础摘要（通达信）
- `stock_financial_balance_sheet_fuyao` — 资产负债表（同花顺）（同花顺）
- `stock_financial_cash_flow_fuyao` — 现金流量表（同花顺）（同花顺）
- `stock_financial_income_fuyao` — 利润表（同花顺）（同花顺）
- `stock_financial_indicators_fuyao` — 财务指标（同花顺）（同花顺）
- `stock_profit_cashflow_summary_tdx` — 利润现金流摘要（通达信）
- `stock_share_capital_tdx` — 股本结构（通达信）

### 资讯快讯（1 个）

- `stock_info_global_sina` — 新浪全球财经快讯（新浪财经）

### 资讯数据（1 个）

- `cls_news_telegraph` — 电报快讯（财联社）

### 资金流向（1 个）

- `eastmoney_stock_moneyflow` — 个股资金流（东方财富）（东方财富）

### 逐笔数据（1 个）

- `stock_zh_a_tick_tx_js` — A股逐笔成交（腾讯财经）

### 题材数据（3 个）

- `cls_market_mainline` — 今日主线机会（财联社）
- `cls_market_wind` — 今日风口板块（财联社）
- `cls_market_wind_stocks` — 风口板块龙头股（财联社）

### 龙虎榜（5 个）

- `stock_lhb_detail_daily_sina` — 龙虎榜每日详情（新浪财经）
- `stock_lhb_ggtj_sina` — 龙虎榜个股上榜统计（新浪财经）
- `stock_lhb_jgmx_sina` — 龙虎榜机构席位明细（新浪财经）
- `stock_lhb_jgzz_sina` — 龙虎榜机构席位追踪（新浪财经）
- `stock_lhb_yytj_sina` — 龙虎榜营业部上榜统计（新浪财经）

### 龙虎榜数据（1 个）

- `eastmoney_dragon_tiger_daily` — 龙虎榜每日汇总（东方财富）

## 四、采集器与数据集（`/v1/data/datasets`）

- `tdx.stock_minute` — 分钟K线（采集器 `tdx.stock_minute`）
- `daily` — 日K线（采集器 `tdx.stock_daily`）
- `trade_cal` — 交易日历（采集器 `trade_cal`）
- `stock_basic_exchange` — 股票列表（交易所）（采集器 `stock_basic_exchange`）
- `short_term_benchmark` — 短线风向标（采集器 `short_term_benchmark`）
- `sector_member` — 板块成分（采集器 `sector_member`）
- `moneyflow` — 个股资金流（采集器 `moneyflow`）
- `minute_live` — 盘中分钟线（快照聚合）（采集器 `minute_live`）
- `minute` — 分钟线行情（采集器 `minute`）
- `market_mood` — 市场情绪（采集器 `market_mood`）
- `limit_board` — 涨跌停板明细（采集器 `limit_board`）
- `index_daily` — 指数日线（采集器 `index_daily`）
- `fund_nav` — 基金净值（采集器 `fund_nav`）
- `fund_etf_dividend` — 基金除权事件（采集器 `fund_etf_dividend`）
- `dragon_tiger_stock` — 龙虎榜个股（采集器 `dragon_tiger_stock`）
- `dragon_tiger_seat` — 龙虎榜游资席位（采集器 `dragon_tiger_seat`）
- `daily_margin` — 每日两融（采集器 `daily_margin`）
- `adj_factor` — 复权因子（采集器 `adj_factor`）

## 五、下载器（`/v1/downloaders`）

- `stock_codes_tdx` — 
- `stock_suspensions_tdx` — 
- `stock_st_list_tdx` — 
- `stock_daily_share_tdx` — 
- `stock_daily_price_limit_tdx` — 
- `stock_capital_changes_tdx` — 
- `stock_kline_daily_tdx` — 
- `stock_kline_minute_tdx` — 
- `stock_adj_factor_tdx` — 
- `stock_limit_ladder_tdx` — 
- `stock_theme_strength_rank_tdx` — 
- `eastmoney_margin_trading` — 
- `eastmoney_margin_market_history` — 
- `stock_trade_calendar_exchange` — 
- `stock_historical_list_exchange` — 
- `stock_basic_info_exchange` — 
- `stock_kline_daily_fuyao` — 

## 六、交易日历缓存（`/v1/trade-calendar/cache`）

```json
{
  "path": "/Users/admin/projects/axdata/data/core/trade_cal.parquet",
  "exists": true,
  "row_count": 13162,
  "open_count": 8853,
  "start_date": "19901219",
  "end_date": "20261231",
  "today": "20261125",
  "today_is_open": true,
  "today_pretrade_date": "20261124",
  "today_next_trade_date": "20261126",
  "covers_today": true,
  "updated_at": "2026-11-23T03:41:55.443239+00:00",
  "legacy_cache_pending": false
}
```
