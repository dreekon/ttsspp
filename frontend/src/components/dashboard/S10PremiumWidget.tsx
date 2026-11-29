/**
 * Dashboard 卡片: S10 溢价 + 动量 — 与看板其它卡片同一套外壳 (sectionCard + SectionTitle)。
 *
 * 展示口径对齐 /s10 页新版 (2026-10-23): 除溢价外带 15 日加权斜率与候选池排名,
 * 底部一行给候选池第 1 名 (即 14:50 信号脚本的「建议买入」标的) 与净值日期。
 * 完整交互 (配置/历史/排序) 仍在 /s10 页, 本卡为只读快照, 点行弹个股详情。
 */
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { ArrowUpRight, ShieldCheck, TrendingUp } from 'lucide-react'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { toNavItems } from '@/lib/listNav'
import { pctClass, SectionTitle } from './shared'

/** 溢价% 与涨跌幅都是百分数口径 (后端已 ×100), 不走 shared 的小数制 fmtStockPct */
function fmtPct(v: number | null | undefined, digits = 2): string {
  if (v == null) return '—'
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`
}

export function S10PremiumWidget({ activeSymbol, onStockClick }: {
  activeSymbol?: string
  onStockClick?: (symbol: string, name?: string, navList?: { symbol: string; name?: string }[]) => void
}) {
  const q = useQuery({
    queryKey: QK.s10Premium,
    queryFn: () => api.s10Premium(),
    // 现价盘中在动, 净值 T-1 不变; 与 /s10 页轮询节奏一致
    refetchInterval: 60_000,
  })
  const data = q.data
  const items = data?.items ?? []
  // 触发行置顶, 其余按溢价降序 (后端已按溢价降序返回)
  const rows = [...items.filter(x => x.status === 'warn'), ...items.filter(x => x.status !== 'warn')]
  const navList = toNavItems(items.map(it => ({ symbol: it.symbol, name: it.name ?? it.code })))
  const top = data?.momentum_pool?.[0]

  return (
    <section className="flex h-full flex-col overflow-hidden rounded-card border border-border bg-surface/80 p-1.5 shadow-[0_1px_2px_hsl(var(--border)/0.4)] backdrop-blur-sm transition-shadow hover:shadow-[0_2px_8px_hsl(var(--border)/0.5)]">
      <SectionTitle
        icon={ShieldCheck}
        title="S10 溢价 / 动量"
        hint={data ? `${data.warn_count} 超阈 · 净值 ${data.nav_date ?? '—'}` : undefined}
        actionNode={(
          <Link
            to="/s10"
            className="inline-flex h-5 w-5 items-center justify-center rounded text-muted transition-colors hover:bg-accent/10 hover:text-accent"
            title="进入 S10 监控"
          >
            <ArrowUpRight className="h-3.5 w-3.5" />
          </Link>
        )}
      />

      {q.isError && <div className="py-4 text-center text-[11px] text-muted">加载失败 — 检查 /api/s10/premium</div>}
      {!q.isError && !data && <div className="py-4 text-center text-[11px] text-muted">加载中…</div>}

      {data && (
        <div className="flex min-h-0 flex-1 flex-col">
          {/* 表头 — 与下方行同一套栅格, 让斜率/排名有列名 */}
          <div className="grid grid-cols-[42px_minmax(0,1fr)_46px_50px_52px_36px] items-center gap-x-2 border-b border-border/40 pb-1 text-[9px] text-muted">
            <span>代码</span>
            <span className="truncate">名称</span>
            <span className="text-right">现价</span>
            <span className="text-right">今涨跌</span>
            <span className="text-right">溢价%</span>
            <span className="text-right">斜率</span>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">
            {rows.map(it => (
              <div
                key={it.symbol}
                onClick={() => onStockClick?.(it.symbol, it.name ?? undefined, navList)}
                title={it.note ?? (it.strong ? '高溢价=强势, 不过滤' : undefined)}
                className={cn(
                  // py-0.5 而非 py-1: 默认布局高度(h=8, 298px)下 10 行 py-1 会超出可视区被截,
                  // 行高 19px 正好放下全池, 也贴近概念热度卡的行密度
                  'grid cursor-pointer grid-cols-[42px_minmax(0,1fr)_46px_50px_52px_36px] items-center gap-x-2 rounded px-0.5 py-0.5 text-[10px] leading-[13px] transition-colors',
                  'border border-transparent hover:border-border/60 hover:bg-elevated/70',
                  it.status === 'warn' && 'bg-warning/5',
                  it.symbol === activeSymbol && 'border-accent/30 bg-accent/10',
                )}
              >
                <span className="font-mono text-foreground">{it.code}</span>
                <span className="flex min-w-0 items-center gap-1">
                  <span className="truncate text-secondary">{it.name ?? '—'}</span>
                  {it.rank === 1 && (
                    <span title="候选池第 1 名" className="shrink-0">
                      <TrendingUp className="h-2.5 w-2.5 text-accent" />
                    </span>
                  )}
                </span>
                <span className="text-right font-mono text-foreground">{it.last != null ? it.last.toFixed(3) : '—'}</span>
                <span className={cn('text-right font-mono', pctClass(it.change_pct))}>{fmtPct(it.change_pct)}</span>
                <span className={cn('text-right font-mono font-medium', pctClass(it.premium_pct))}>{fmtPct(it.premium_pct)}</span>
                <span className={cn('text-right font-mono', it.rank != null ? 'text-accent' : 'text-muted/60')}>
                  {it.slope != null ? it.slope.toFixed(2) : '—'}
                </span>
              </div>
            ))}
            {rows.length === 0 && <div className="py-4 text-center text-[11px] text-muted">暂无数据</div>}
          </div>

          {/* 动量摘要: 第 1 名 = 14:50 信号脚本的「建议买入」标的; 右侧池均值 (超阈数已在标题栏) */}
          <div className="mt-1 flex items-center justify-between gap-2 border-t border-border/40 pt-1 text-[10px]">
            <span className="flex min-w-0 items-center gap-1">
              {top
                ? <>
                    <span className="shrink-0 text-muted">候选第1</span>
                    <span className="truncate font-mono text-accent">{top.code}</span>
                    <span className="shrink-0 font-mono text-secondary">{top.slope != null ? top.slope.toFixed(2) : '—'}</span>
                    {top.slope != null && data.strategy_params && top.slope > data.strategy_params.slope_max_buy && (
                      <span className="shrink-0 text-warning">过热不追</span>
                    )}
                  </>
                : <span className="text-muted">候选池空 · 空仓等待</span>}
            </span>
            <span className="shrink-0 font-mono text-muted">
              池均 {fmtPct(data.pool_avg_premium)}
            </span>
          </div>
        </div>
      )}
    </section>
  )
}
