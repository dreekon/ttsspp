/**
 * 交易记录页 — 同花顺历史成交导入后的流水 / 持仓 / 汇总。
 *
 * 数据来源: LGDB「资金流水」表（读服务在 NAS 10.10.10.10:7899，见
 * backend/app/services/lgdb_endpoint.py），由
 * scripts/trading/scripts/import_trades.py 从同花顺「历史成交」导出导入。
 * 本页只读，不提供录入 —— 保证账目只有导出这一个入口。
 *
 * 三个视图:
 *  - 持仓: 买卖净额推算的当前持仓（没卖完的继续持有）
 *  - 明细: 逐笔成交流水，可按日期/代码/操作过滤
 *  - 汇总: 按标的聚合买卖次数/数量/金额/费用
 */
import { useEffect, useMemo, useState } from 'react'
import { RefreshCw, Loader2, Wallet, ListOrdered, PieChart } from 'lucide-react'
import { cn } from '@/lib/cn'
import {
  api,
  type TradePosition,
  type TradeRecord,
  type TradeSummaryItem,
} from '@/lib/api'

type Tab = 'positions' | 'records' | 'summary'

const TABS: { id: Tab; label: string; icon: typeof Wallet }[] = [
  { id: 'positions', label: '持仓', icon: Wallet },
  { id: 'records', label: '明细', icon: ListOrdered },
  { id: 'summary', label: '汇总', icon: PieChart },
]

/** 操作类型配色（买入红/卖出绿，与 A 股习惯一致） */
function actionCls(action: string): string {
  if (action.includes('买')) return 'text-bull'
  if (action.includes('卖')) return 'text-bear'
  return 'text-muted'
}

function fmtNum(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

function fmtMoney(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v)) return '—'
  return v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function Trades() {
  const [tab, setTab] = useState<Tab>('positions')
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)

  const [positions, setPositions] = useState<TradePosition[]>([])
  const [posMeta, setPosMeta] = useState<{ total_cost: number; cash: number | null; note: string } | null>(null)
  const [records, setRecords] = useState<TradeRecord[]>([])
  const [recTotal, setRecTotal] = useState(0)
  const [summary, setSummary] = useState<TradeSummaryItem[]>([])
  const [health, setHealth] = useState<{ rows: number; days: number; first: string | null; last: string | null } | null>(null)

  // 明细过滤
  const [codeFilter, setCodeFilter] = useState('')
  const [actionFilter, setActionFilter] = useState('')

  const load = async () => {
    setLoading(true)
    setErr(null)
    try {
      const [pos, rec, sum, h] = await Promise.all([
        api.tradePositions().catch(() => null),
        api.trades({ limit: 1000 }).catch(() => null),
        api.tradeSummary().catch(() => null),
        api.tradesHealth().catch(() => null),
      ])
      if (pos) {
        setPositions(pos.items)
        setPosMeta({ total_cost: pos.total_cost, cash: pos.cash_balance, note: pos.note })
      }
      if (rec) {
        setRecords(rec.items)
        setRecTotal(rec.total)
        if (rec.error) setErr(rec.error)
      }
      if (sum) setSummary(sum.items)
      if (h) setHealth(h)
    } catch (e) {
      setErr(String(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  const actions = useMemo(
    () => Array.from(new Set(records.map(r => r.action))).sort(),
    [records],
  )

  const filteredRecords = useMemo(() => {
    let out = records
    if (codeFilter.trim()) {
      const q = codeFilter.trim()
      out = out.filter(r => r.code.includes(q) || (r.name || '').includes(q))
    }
    if (actionFilter) out = out.filter(r => r.action === actionFilter)
    return out
  }, [records, codeFilter, actionFilter])

  const totalCost = posMeta?.total_cost ?? 0

  return (
    <div className="flex h-full flex-col gap-3 p-4">
      {/* 头部 */}
      <div className="flex items-center justify-between">
        <div className="flex items-baseline gap-3">
          <h1 className="text-lg font-semibold">交易记录</h1>
          {health && (
            <span className="text-xs text-muted">
              LGDB 资金流水 {health.rows} 条 · {health.days} 个交易日
              {health.first && health.last ? ` · ${health.first} ~ ${health.last}` : ''}
            </span>
          )}
        </div>
        <button
          onClick={() => void load()}
          disabled={loading}
          className="flex items-center gap-1 rounded-md border border-border px-2.5 py-1 text-xs text-muted transition hover:bg-surface-hover hover:text-fg disabled:opacity-50"
        >
          {loading ? <Loader2 size={12} className="animate-spin" /> : <RefreshCw size={12} />}
          刷新
        </button>
      </div>

      {err && (
        <div className="rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-xs text-warning">
          {err}
        </div>
      )}

      {/* 概览卡 */}
      <div className="grid grid-cols-3 gap-3">
        <MiniCard label="当前持仓" value={`${positions.length} 只`} />
        <MiniCard label="持仓成本" value={fmtMoney(totalCost)} />
        <MiniCard label="资金余额" value={fmtMoney(posMeta?.cash ?? null)} />
      </div>

      {/* Tab */}
      <div className="flex gap-1 border-b border-border">
        {TABS.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            onClick={() => setTab(id)}
            className={cn(
              'flex items-center gap-1.5 border-b-2 px-3 py-1.5 text-xs transition',
              tab === id
                ? 'border-primary text-fg'
                : 'border-transparent text-muted hover:text-fg',
            )}
          >
            <Icon size={12} />
            {label}
          </button>
        ))}
      </div>

      {loading && records.length === 0 ? (
        <div className="flex flex-1 items-center justify-center text-sm text-muted">
          <Loader2 size={16} className="mr-2 animate-spin" /> 加载中…
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-auto">
          {tab === 'positions' && <PositionsTable items={positions} note={posMeta?.note} />}
          {tab === 'records' && (
            <RecordsTable
              items={filteredRecords}
              total={recTotal}
              actions={actions}
              codeFilter={codeFilter}
              actionFilter={actionFilter}
              onCodeChange={setCodeFilter}
              onActionChange={setActionFilter}
            />
          )}
          {tab === 'summary' && <SummaryTable items={summary} />}
        </div>
      )}
    </div>
  )
}

function MiniCard({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md border border-border bg-surface px-3 py-2">
      <div className="text-[11px] text-muted">{label}</div>
      <div className="mt-0.5 text-base font-semibold tabular-nums">{value}</div>
    </div>
  )
}

function Th({ children, right }: { children: React.ReactNode; right?: boolean }) {
  return (
    <th
      className={cn(
        'sticky top-0 z-10 whitespace-nowrap border-b border-border bg-surface px-2 py-1.5 text-[11px] font-medium text-muted',
        right ? 'text-right' : 'text-left',
      )}
    >
      {children}
    </th>
  )
}

function Td({ children, right, cls }: { children: React.ReactNode; right?: boolean; cls?: string }) {
  return (
    <td className={cn('whitespace-nowrap px-2 py-1 text-xs tabular-nums', right && 'text-right', cls)}>
      {children}
    </td>
  )
}

function PositionsTable({ items, note }: { items: TradePosition[]; note?: string }) {
  if (items.length === 0) {
    return <div className="py-10 text-center text-sm text-muted">当前无持仓</div>
  }
  return (
    <>
      <table className="w-full border-collapse">
        <thead>
          <tr>
            <Th>代码</Th>
            <Th>名称</Th>
            <Th right>持仓</Th>
            <Th right>成本价</Th>
            <Th right>成本金额</Th>
            <Th>最后成交</Th>
            <Th right>资金余额</Th>
          </tr>
        </thead>
        <tbody>
          {items.map(p => (
            <tr key={p.code} className="hover:bg-surface-hover">
              <Td>{p.code}</Td>
              <Td>{p.name}</Td>
              <Td right cls="font-medium">{fmtNum(p.qty, 0)}</Td>
              <Td right>{fmtNum(p.cost_price, 4)}</Td>
              <Td right>{fmtMoney(p.cost_amount)}</Td>
              <Td>{p.last_date ?? '—'}</Td>
              <Td right>{fmtMoney(p.cash_balance)}</Td>
            </tr>
          ))}
        </tbody>
      </table>
      {note && <div className="mt-2 text-[11px] text-muted">{note}</div>}
    </>
  )
}

function RecordsTable({
  items, total, actions, codeFilter, actionFilter, onCodeChange, onActionChange,
}: {
  items: TradeRecord[]
  total: number
  actions: string[]
  codeFilter: string
  actionFilter: string
  onCodeChange: (v: string) => void
  onActionChange: (v: string) => void
}) {
  return (
    <>
      <div className="mb-2 flex items-center gap-2">
        <input
          value={codeFilter}
          onChange={e => onCodeChange(e.target.value)}
          placeholder="代码/名称过滤"
          className="h-6 w-40 rounded border border-border bg-surface px-2 text-xs outline-none focus:border-primary"
        />
        <select
          value={actionFilter}
          onChange={e => onActionChange(e.target.value)}
          className="h-6 rounded border border-border bg-surface px-1.5 text-xs outline-none focus:border-primary"
        >
          <option value="">全部操作</option>
          {actions.map(a => (
            <option key={a} value={a}>{a}</option>
          ))}
        </select>
        <span className="text-[11px] text-muted">
          显示 {items.length} / 共 {total} 条
        </span>
      </div>
      <table className="w-full border-collapse">
        <thead>
          <tr>
            <Th>成交日期</Th>
            <Th>代码</Th>
            <Th>名称</Th>
            <Th>操作</Th>
            <Th right>数量</Th>
            <Th right>均价</Th>
            <Th right>金额</Th>
            <Th right>费用</Th>
            <Th right>资金余额</Th>
          </tr>
        </thead>
        <tbody>
          {items.map(r => (
            <tr key={`${r.date}-${r.seq}`} className="hover:bg-surface-hover">
              <Td>{r.date}</Td>
              <Td>{r.code}</Td>
              <Td>{r.name}</Td>
              <Td cls={actionCls(r.action)}>{r.action}</Td>
              <Td right>{fmtNum(r.qty, 0)}</Td>
              <Td right>{fmtNum(r.price, 3)}</Td>
              <Td right>{fmtMoney(r.amount)}</Td>
              <Td right cls="text-muted">{fmtNum(r.fee, 2)}</Td>
              <Td right>{fmtMoney(r.cash_balance)}</Td>
            </tr>
          ))}
        </tbody>
      </table>
      {items.length === 0 && <div className="py-10 text-center text-sm text-muted">无匹配记录</div>}
    </>
  )
}

function SummaryTable({ items }: { items: TradeSummaryItem[] }) {
  if (items.length === 0) {
    return <div className="py-10 text-center text-sm text-muted">无汇总数据</div>
  }
  return (
    <table className="w-full border-collapse">
      <thead>
        <tr>
          <Th>代码</Th>
          <Th>名称</Th>
          <Th right>买次</Th>
          <Th right>卖次</Th>
          <Th right>买入数量</Th>
          <Th right>卖出数量</Th>
          <Th right>净额</Th>
          <Th right>买入金额</Th>
          <Th right>卖出金额</Th>
          <Th right>费用</Th>
          <Th>首次</Th>
          <Th>最近</Th>
        </tr>
      </thead>
      <tbody>
        {items.map(s => (
          <tr key={s.code} className="hover:bg-surface-hover">
            <Td>{s.code}</Td>
            <Td>{s.name}</Td>
            <Td right cls="text-bull">{s.buy_count}</Td>
            <Td right cls="text-bear">{s.sell_count}</Td>
            <Td right>{fmtNum(s.buy_qty, 0)}</Td>
            <Td right>{fmtNum(s.sell_qty, 0)}</Td>
            <Td right cls={s.net_qty > 0 ? 'text-bull font-medium' : ''}>{fmtNum(s.net_qty, 0)}</Td>
            <Td right>{fmtMoney(s.buy_amount)}</Td>
            <Td right>{fmtMoney(s.sell_amount)}</Td>
            <Td right cls="text-muted">{fmtNum(s.fee, 2)}</Td>
            <Td>{s.first_date ?? '—'}</Td>
            <Td>{s.last_date ?? '—'}</Td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
