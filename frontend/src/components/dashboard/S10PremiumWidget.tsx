/**
 * Dashboard 卡片: S10 溢价精简版 — 状态行 + 触发/前3行 + 入口链接。
 * 完整交互在 /s10 页面 (本卡为只读快照)。
 */
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { AlertTriangle, ArrowUpRight, ShieldCheck, Loader2 } from 'lucide-react'
import { cn } from '@/lib/cn'

interface S10Item {
  symbol: string
  code: string
  last: number | null
  /** 今日涨跌幅 (%), 后端按「现价 vs 昨收」计算; 行情非当日时为 null */
  change_pct?: number | null
  nav: number | null
  premium_pct: number | null
  status: 'ok' | 'warn' | 'strong' | 'stale' | 'no_data'
}
interface S10Resp {
  items: S10Item[]
  warn_count: number
  pool_avg_premium: number | null
  nav_date: string | null
}

function fmtPct(v: number | null | undefined): string {
  if (v == null) return '—'
  return (v > 0 ? '+' : '') + v.toFixed(2) + '%'
}
function premCls(v: number | null | undefined): string {
  if (v == null) return 'text-muted'
  return v > 0 ? 'text-bull' : v < 0 ? 'text-bear' : 'text-muted'
}

export function S10PremiumWidget() {
  const [data, setData] = useState<S10Resp | null>(null)
  const [err, setErr] = useState(false)

  useEffect(() => {
    let alive = true
    async function load() {
      try {
        const r = await fetch('/api/s10/premium')
        if (!r.ok) throw new Error()
        const j: S10Resp = await r.json()
        if (alive) { setData(j); setErr(false) }
      } catch { if (alive) setErr(true) }
    }
    void load()
    const t = setInterval(load, 60_000)
    return () => { alive = false; clearInterval(t) }
  }, [])

  const items = data?.items ?? []
  const top = [...items.filter(x => x.status === 'warn'), ...items.filter(x => x.status !== 'warn')].slice(0, 5)

  return (
    <section className="flex h-full flex-col overflow-hidden">
      <div className="mb-1.5 flex items-center justify-between">
        <div className="flex items-center gap-1.5">
          {(data?.warn_count ?? 0) > 0
            ? <AlertTriangle className="h-3.5 w-3.5 text-warning" />
            : <ShieldCheck className="h-3.5 w-3.5 text-bull" />}
          <span className="text-xs font-semibold text-foreground">S10 溢价</span>
          {data && (
            <span className={cn('rounded px-1 py-0.5 text-[10px]', data.warn_count > 0 ? 'bg-warning/20 text-warning' : 'bg-elevated text-muted')}>
              {data.warn_count} 超阈
            </span>
          )}
        </div>
        <Link to="/s10" className="inline-flex h-5 w-5 items-center justify-center rounded text-muted hover:text-accent hover:bg-accent/10" title="进入 S10 监控">
          <ArrowUpRight className="h-3.5 w-3.5" />
        </Link>
      </div>
      {err && <div className="text-[11px] text-muted">加载失败</div>}
      {!err && !data && <Loader2 className="mx-auto my-4 h-4 w-4 animate-spin text-muted" />}
      {!err && data && (
        <div className="min-h-0 flex-1 overflow-y-auto">
          <table className="w-full text-[11px]">
            <tbody>
              {top.map(it => (
                <tr key={it.symbol} className={cn('border-b border-border/30 last:border-0', it.status === 'warn' && 'bg-warning/5')}>
                  <td className="py-1 pl-1 font-mono text-foreground">{it.code}</td>
                  <td className="py-1 text-right font-mono text-secondary">{it.last != null ? it.last.toFixed(3) : '—'}</td>
                  <td className={cn('py-1 text-right font-mono', premCls(it.change_pct))}>{fmtPct(it.change_pct)}</td>
                  <td className={cn('py-1 pr-1 text-right font-mono font-medium', premCls(it.premium_pct))}>{fmtPct(it.premium_pct)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="px-1 pt-1 text-[10px] text-muted">净值 {data.nav_date ?? '—'} · 点击右上角进完整页</div>
        </div>
      )}
    </section>
  )
}
