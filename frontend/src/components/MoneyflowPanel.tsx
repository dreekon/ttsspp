/**
 * 个股主力资金面板 — /api/moneyflow/daily 近 60 日资金流。
 * 展示: 汇总行(近5/20日主力净额) + ECharts 柱状图(主力净流入, 红涨绿跌)。
 * 数据源: AxData `moneyflow` 表 (默认; 桥 /moneyflow 仅作回退, 单位元)。
 */
import { useEffect, useRef, useState } from 'react'
import * as echarts from 'echarts'
import { Loader2 } from 'lucide-react'
import { useChartTheme, useTheme } from '@/lib/theme'

interface MfRow {
  date: string | number
  main_net: number
}

export function MoneyflowPanel({ symbol }: { symbol: string }) {
  const [rows, setRows] = useState<MfRow[] | null>(null)
  const [err, setErr] = useState(false)
  const chartRef = useRef<HTMLDivElement>(null)
  const chartTheme = useChartTheme()
  const themeName = useTheme()

  useEffect(() => {
    let alive = true
    setRows(null); setErr(false)
    fetch('/api/moneyflow/daily?symbol=' + encodeURIComponent(symbol) + '&days=60')
      .then(r => r.json())
      .then(j => { if (alive) setRows(j.rows ?? []) })
      .catch(() => { if (alive) setErr(true) })
    return () => { alive = false }
  }, [symbol])

  useEffect(() => {
    if (!rows || !chartRef.current) return
    const chart = echarts.init(chartRef.current, themeName === 'dark' ? 'dark' : undefined)
    const dates = rows.map(r => String(r.date).replace(/(\d{4})(\d{2})(\d{2})/, '$1-$2-$3'))
    const vals = rows.map(r => Math.round((r.main_net ?? 0) / 1e4))  // 元 → 万元
    chart.setOption({
      backgroundColor: 'transparent',
      grid: { left: 8, right: 8, top: 10, bottom: 18, containLabel: true },
      tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: dates, axisLabel: { fontSize: 9 } },
      yAxis: { type: 'value', axisLabel: { fontSize: 9, formatter: (v: number) => v + '万' } },
      series: [{
        type: 'bar',
        data: vals.map(v => ({ value: v, itemStyle: { color: v >= 0 ? '#e05252' : '#2e9e5b' } })),
        barMaxWidth: 8,
      }],
    })
    const onResize = () => chart.resize()
    window.addEventListener('resize', onResize)
    return () => { window.removeEventListener('resize', onResize); chart.dispose() }
  }, [rows, chartTheme, themeName])

  const sum = (n: number) => {
    if (!rows || rows.length === 0) return null
    return rows.slice(-n).reduce((a, r) => a + (r.main_net ?? 0), 0)
  }
  const fmtWan = (v: number | null) => v == null ? '—' : (v / 1e4).toFixed(0) + ' 万'

  return (
    <div className="mt-3 rounded border border-border/50 bg-base/30 p-3">
      <div className="mb-2 flex items-center justify-between">
        <span className="text-xs font-semibold text-foreground">主力资金 (近60日)</span>
        <div className="flex gap-3 text-[11px] text-muted font-mono">
          <span>5日 <span className={sum(5) != null && (sum(5) as number) >= 0 ? 'text-bull' : 'text-bear'}>{fmtWan(sum(5))}</span></span>
          <span>20日 <span className={sum(20) != null && (sum(20) as number) >= 0 ? 'text-bull' : 'text-bear'}>{fmtWan(sum(20))}</span></span>
        </div>
      </div>
      {err && <div className="text-[11px] text-muted">资金流加载失败 (桥不可用?)</div>}
      {!err && !rows && <Loader2 className="h-4 w-4 animate-spin text-muted" />}
      {rows && rows.length === 0 && <div className="text-[11px] text-muted">无资金流数据 (北交所/ETF 无此数据)</div>}
      {rows && rows.length > 0 && <div ref={chartRef} className="h-36 w-full" />}
      <div className="mt-1 text-[10px] text-muted">口径: AxData 资金流表 · 主力=超大+大单净额 · 单位元</div>
    </div>
  )
}
