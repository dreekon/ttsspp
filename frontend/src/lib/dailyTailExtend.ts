import type { KlineRow, QuoteFreshness } from './api'
import { advanceQuoteFreshness } from './quote-freshness'
import type { TailExtendQuoteDates } from './minuteTailExtend'

interface DailyLiveRow {
  symbol: string
  asset_type?: string | null
  date?: string | null
  open?: number | null
  high?: number | null
  low?: number | null
  close?: number | null
  quote_freshness?: QuoteFreshness | null
}

/**
 * 该行能否用于尾部修补。
 *
 * ETF/LOF 的实时源（桥/gtimg）不带成交时间，后端 enriched 的 quote_ts 全为空，
 * freshness 只能是 unknown；若一律阻断，自选迷你日K会在盘中停止更新。
 * 因此只对「缺时间戳导致的 unknown」放行 ETF，价格/日期仍由后续校验兜底；
 * stale/delayed/missing 与股票的 unknown 继续阻断。
 */
function blocksTailExtend(live: DailyLiveRow | undefined, nowMs: number): boolean {
  if (!live?.quote_freshness) return false
  const state = advanceQuoteFreshness(live.quote_freshness, nowMs - live.quote_freshness.checked_at).state
  if (state === 'unknown' && live.asset_type === 'etf' && live.quote_freshness.quote_ts == null) return false
  return ['stale', 'delayed', 'unknown', 'missing'].includes(state)
}

/** 自选日K尾部修补；只生成展示序列，不修改查询缓存。 */
export function extendDailyTail(
  base: Record<string, KlineRow[]>,
  liveRows: DailyLiveRow[] | undefined,
  quoteDates: TailExtendQuoteDates | null | undefined,
): Record<string, KlineRow[]> {
  if (!liveRows?.length) return base
  const liveBySymbol = new Map(liveRows.map(row => [row.symbol, row]))
  const patched: Record<string, KlineRow[]> = {}
  for (const [symbol, rows] of Object.entries(base)) {
    const live = liveBySymbol.get(symbol)
    if (blocksTailExtend(live, Date.now())) { patched[symbol] = rows; continue }
    // 新后端给出逐行日期；旧后端仅按资产日期回退，不能使用混合列表的全局最旧日。
    const asset = (live?.asset_type ?? 'stock') as keyof TailExtendQuoteDates
    const asOf = live?.date ?? quoteDates?.[asset]
    const { open, high, low, close } = live ?? {}
    if (!rows.length || !asOf || !/^\d{4}-\d{2}-\d{2}$/.test(asOf)
      || [open, high, low, close].some(v => typeof v !== 'number' || !Number.isFinite(v) || v <= 0)) {
      patched[symbol] = rows
      continue
    }
    const candle = { date: asOf, open: open!, high: high!, low: low!, close: close! }
    const last = rows[rows.length - 1]
    patched[symbol] = last.date === asOf
      ? [...rows.slice(0, -1), { ...last, ...candle }]
      : last.date < asOf ? [...rows, candle] : rows
  }
  return patched
}
