/**
 * S10 ETF 溢价监控页 — 现价(fuyao实时) vs T-1净值(AxData) 逐只溢价 + 规则状态。
 *
 * 规则口径 (2026-08-07 回测定稿, 与后端 /api/s10/premium 一致):
 * - 160723/513100 溢价>10% → ⚠️ + 历史胜率文案 (不硬跳过, 人工决策)
 * - 513310/501225 高溢价=强势, 豁免告警
 *
 * 动量口径 (与 14:50 实盘信号 s10_live_signal.py 同源, 原语在 services/s10_momentum.py):
 * - 15 日加权斜率 ≥ 0.085 进候选池, 按斜率降序排名; 斜率 > 2.55 不追
 * - ATR14×2 止损 (保底成本×0.85); 跌出前 3 或与第 1 名差距 >15% 切换
 * - 页面只读展示, 不参与交易决策
 *
 * 交互: 列排序 / 行展开(口径详情+操作链接) / 30s 自动刷新
 */
import { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, RefreshCw, Loader2, ShieldCheck, Settings, History } from 'lucide-react'
import { cn } from '@/lib/cn'
import { api, type S10Config, type S10HistoryResp, type S10PremiumItem, type S10PremiumResp, type S10StrategyParams } from '@/lib/api'
import { StockPreviewDialog } from '@/components/StockPreviewDialog'

/** 与后端契约对齐的类型 — 单一来源 lib/api.ts (看板 S10 卡共用同一份) */
type S10Item = S10PremiumItem
type S10Params = S10StrategyParams
type S10Resp = S10PremiumResp

type SortKey = 'premium_pct' | 'code' | 'last' | 'nav' | 'change_pct' | 'slope' | 'rank'

const STATUS_META: Record<S10Item['status'], { label: string; cls: string }> = {
  warn:    { label: '⚠️ 溢价超限', cls: 'text-warning bg-warning/10' },
  strong:  { label: '🟢 强势(豁免)', cls: 'text-bull' },
  ok:      { label: '正常', cls: 'text-muted' },
  stale:   { label: '净值过期', cls: 'text-muted' },
  no_data: { label: '无数据', cls: 'text-muted/60' },
}

function fmtPct(v: number | null | undefined): string {
  if (v == null) return '—'
  return (v > 0 ? '+' : '') + v.toFixed(2) + '%'
}
function premCls(v: number | null | undefined): string {
  if (v == null) return 'text-muted'
  return v > 0 ? 'text-bull' : v < 0 ? 'text-bear' : 'text-muted'
}
/** 策略参数兜底: 后端未返回时用脚本常量 (s10_live_signal.py), 只影响文案不参与计算 */
const PARAMS_FALLBACK: S10Params = {
  slope_period: 15, slope_min: 0.085, slope_max_buy: 2.55,
  atr_period: 14, atr_multiplier: 2.0, atr_min_stop: 0.85,
  top_n: 3, rank_gap_switch: 0.15,
}
function slopeHint(it: S10Item, period: number): string {
  if (it.slope == null) return '日K 不足或无数据, 斜率不可算'
  const parts = [`${period}日加权斜率 ${it.slope.toFixed(4)} (${it.slope_basis ?? 'local_daily'})`]
  if (it.atr14 != null) parts.push(`ATR14 ${it.atr14.toFixed(4)}`)
  if (it.kline_date) parts.push(`日K至 ${it.kline_date}`)
  return parts.join(' · ')
}

export function S10Premium() {
  const [sortKey, setSortKey] = useState<SortKey>('premium_pct')
  const [sortDesc, setSortDesc] = useState(true)
  const [preview, setPreview] = useState<{ symbol: string; name?: string } | null>(null)
  const [updatedAt, setUpdatedAt] = useState<string>('')

  // 30s 轮询: 现价盘中在动, 净值 T-1 不变 (走 api.ts 统一封装与契约类型)
  const [data, setData] = useState<S10Resp | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isFetching, setIsFetching] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  async function load() {
    setIsFetching(true)
    try {
      const j = await api.s10Premium()
      setData(j)
      setErr(null)
      setUpdatedAt(new Date().toLocaleTimeString('zh-CN', { hour12: false }))
    } catch (e) {
      setErr(String(e))
    } finally {
      setIsLoading(false)
      setIsFetching(false)
    }
  }

  // 首次 + 30s 轮询。必须用 useEffect: 此前写成 useMemo, 返回的 cleanup 被忽略,
  // 离开页面后 interval 不会清, 反复进出会把轮询叠加成 N 倍请求。
  useEffect(() => {
    void load()
    const t = setInterval(() => { void load() }, 30_000)
    return () => clearInterval(t)
  }, [])

  const items = data?.items ?? []
  // 净值日期不齐的标的 (QDII/LOF 源端 T+1 常老一两天): 只报全池最新日会掩盖它们
  const navLag = data?.nav_lag ?? []
  const lagDates = Array.from(new Set(navLag.map(l => l.nav_date))).sort().join('/')
  // 策略参数与候选池: 后端单一来源; 参数缺失时回退脚本常量 (仅文案)
  const p: S10Params = data?.strategy_params ?? PARAMS_FALLBACK
  const pool = data?.momentum_pool ?? []
  const sorted = useMemo(() => {
    const arr = [...items]
    arr.sort((a, b) => {
      if (sortKey === 'code') return sortDesc ? b.code.localeCompare(a.code) : a.code.localeCompare(b.code)
      const av = a[sortKey] as number | null | undefined
      const bv = b[sortKey] as number | null | undefined
      // 空值恒排末尾 (斜率可为负, 不能用固定哨兵值代替 null)
      if (av == null && bv == null) return 0
      if (av == null) return 1
      if (bv == null) return -1
      return sortDesc ? bv - av : av - bv
    })
    // 默认按溢价排序时, 触发行置顶; 用户改按其他列排序时完全按该列排, 否则「排序无效」
    if (sortKey !== 'premium_pct') return arr
    return [...arr.filter(x => x.status === 'warn'), ...arr.filter(x => x.status !== 'warn')]
  }, [items, sortKey, sortDesc])

  function clickSort(k: SortKey) {
    if (sortKey === k) setSortDesc(d => !d)
    else { setSortKey(k); setSortDesc(true) }
  }

  // ── ⚙️ 池配置 Dialog (二期C) ──
  const [cfgOpen, setCfgOpen] = useState(false)
  const [cfg, setCfg] = useState<S10Config | null>(null)
  const [cfgSaving, setCfgSaving] = useState(false)
  // ── 📋 历史 Dialog (二期A) ──
  const [histOpen, setHistOpen] = useState(false)
  const [hist, setHist] = useState<S10HistoryResp | null>(null)

  function openCfg() {
    api.s10Config().then(setCfg).catch(() => setCfg(null))
    setCfgOpen(true)
  }
  function saveCfg() {
    if (!cfg) return
    setCfgSaving(true)
    api.s10SaveConfig({ pool: cfg.pool, warn: cfg.warn, strong: cfg.strong, threshold: cfg.threshold })
      .then(() => { setCfgOpen(false); void load() })
      .finally(() => setCfgSaving(false))
  }
  function toggle(list: string[], v: string): string[] {
    return list.includes(v) ? list.filter(x => x !== v) : [...list, v]
  }
  function openHist() {
    api.s10History().then(setHist).catch(() => setHist(null))
    setHistOpen(true)
  }

  return (
    <div className="mx-auto max-w-5xl space-y-3 p-3">
      {/* 页头 */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-base font-semibold text-foreground">S10 ETF 溢价监控</h1>
          <p className="text-[11px] text-muted">
            现价=fuyao 实时 · 净值=AxData T-1 ({data?.nav_date ?? '—'}) · 30s 自动刷新
            {navLag.length > 0 && (
              <span
                className="ml-1 text-amber-600 dark:text-amber-400"
                title={navLag.map(l => `${l.symbol} ${l.name ?? ''} 净值 ${l.nav_date}`).join('\n')}
              >
                · {navLag.length} 只滞后至 {lagDates}
              </span>
            )}
            {updatedAt ? ' · 更新 ' + updatedAt : ''}
          </p>
        </div>
        <div className="flex gap-1.5">
          <button onClick={openHist} className="flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:bg-elevated hover:text-foreground transition-colors" title="触发历史">
            <History className="h-3.5 w-3.5" />历史
          </button>
          <button onClick={openCfg} className="flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:bg-elevated hover:text-foreground transition-colors" title="池配置">
            <Settings className="h-3.5 w-3.5" />配置
          </button>
          <button onClick={() => void load()} className="flex items-center gap-1 rounded-btn border border-border px-2 py-1 text-xs text-secondary hover:bg-elevated hover:text-foreground transition-colors" title="手动刷新">
            {isFetching ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <RefreshCw className="h-3.5 w-3.5" />}
            刷新
          </button>
        </div>
      </div>

      {err && (
        <div className="rounded-card border border-warning/40 bg-warning/10 p-2.5 text-xs text-foreground">
          加载失败: {err} — 检查后端 /api/s10/premium
        </div>
      )}

      {/* 状态栏 */}
      <div
        className={cn(
          'flex items-center gap-3 rounded-card border p-2.5 text-xs',
          (data?.warn_count ?? 0) > 0
            ? 'border-warning/40 bg-warning/10 text-foreground'
            : 'border-border bg-surface/80 text-secondary',
        )}
      >
        {(data?.warn_count ?? 0) > 0 ? (
          <>
            <AlertTriangle className="h-4 w-4 shrink-0 text-warning" />
            <span className="font-medium">
              ⚠️ {data!.warn_count} 只溢价超 10% 阈值 (160723/513100 规则) — 人工决策, 不自动跳过
            </span>
          </>
        ) : (
          <>
            <ShieldCheck className="h-4 w-4 shrink-0 text-bull" />
            <span>池内无溢价告警 · 全部正常</span>
          </>
        )}
        <span className="ml-auto font-mono text-[11px] text-muted">
          池均值 {data?.pool_avg_premium != null ? fmtPct(data.pool_avg_premium) : '—'}
        </span>
      </div>

      {/* 主表: 加了斜率/排名两列后窄屏必然超宽, 用横向滚动兜住 (不再被 overflow-hidden 裁掉) */}
      <div className="overflow-x-auto rounded-card border border-border bg-surface/80">
        <table className="w-full min-w-[720px] text-xs">
          <thead>
            <tr className="border-b border-border bg-elevated/40 text-muted">
              {([
                ['code', '代码'], ['name', '名称'], ['last', '现价'], ['change_pct', '今涨跌'],
                ['nav', 'T-1净值'], ['premium_pct', '溢价%'],
                ['slope', `斜率${data?.strategy_params ? `(${data.strategy_params.slope_period}日)` : ''}`],
                ['rank', '排名'],
              ] as [SortKey | 'name', string][]).map(([k, label]) => (
                <th
                  key={k}
                  className={cn(
                    'px-2 py-1.5 text-left font-medium',
                    k === 'name' ? 'text-muted' : 'cursor-pointer select-none hover:text-foreground',
                  )}
                  onClick={() => k !== 'name' && clickSort(k as SortKey)}
                  title={k === 'name' ? undefined : '点击排序'}
                >
                  {label}
                  {sortKey === k && <span className="ml-0.5">{sortDesc ? '▾' : '▴'}</span>}
                </th>
              ))}
              <th className="px-2 py-1.5 text-left font-medium">状态</th>
            </tr>
          </thead>
          <tbody>
            {isLoading && (
              <tr><td colSpan={9} className="p-6 text-center text-muted"><Loader2 className="mx-auto h-4 w-4 animate-spin" /></td></tr>
            )}
            {!isLoading && sorted.length === 0 && !err && (
              <tr><td colSpan={9} className="p-6 text-center text-muted">暂无数据 — 检查 AxData 净值表与行情服务</td></tr>
            )}
            {sorted.map(it => {
              const meta = STATUS_META[it.status]
              return (
                <tr
                  key={it.symbol}
                  className={cn(
                    'cursor-pointer border-b border-border/50 transition-colors hover:bg-elevated/40',
                    it.status === 'warn' && 'bg-warning/5',
                  )}
                  onClick={() => setPreview({ symbol: it.symbol, name: it.name ?? undefined })}
                  title="点击查看个股详情"
                >
                  <td className="px-2 py-1.5 font-mono text-foreground">{it.code}</td>
                  <td className="px-2 py-1.5 text-foreground">{it.name ?? '—'}</td>
                  <td className="px-2 py-1.5 font-mono text-foreground">{it.last != null ? it.last.toFixed(3) : '—'}</td>
                  <td className={cn('px-2 py-1.5 font-mono font-medium', premCls(it.change_pct))}>
                    {fmtPct(it.change_pct)}
                  </td>
                  <td className="px-2 py-1.5 font-mono text-secondary">{it.nav != null ? it.nav.toFixed(4) : '—'}</td>
                  <td className={cn('px-2 py-1.5 font-mono font-medium', premCls(it.premium_pct))}>
                    {fmtPct(it.premium_pct)}
                  </td>
                  <td className={cn('px-2 py-1.5 font-mono', premCls(it.slope))} title={slopeHint(it, p.slope_period)}>
                    {it.slope != null ? it.slope.toFixed(4) : '—'}
                  </td>
                  <td className="px-2 py-1.5 font-mono">
                    {it.rank != null
                      ? <span className={cn('rounded px-1.5 py-0.5', it.rank === 1 ? 'bg-accent/15 text-accent' : 'text-secondary')}>#{it.rank}</span>
                      : <span className="text-muted/60">—</span>}
                  </td>
                  <td className="px-2 py-1.5">
                    <span className={cn('rounded px-1.5 py-0.5', meta.cls)}>{meta.label}</span>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      {/* 表格下方: 规则备注 (原末列) + 规则口径, 合成一块 — 长文案不再撑宽表格 */}
      <div className="rounded-card border border-border bg-surface/60 p-2.5 text-[11px] text-secondary">
        <div className="mb-1 font-medium text-foreground">备注</div>
        <ul className="space-y-0.5">
          {sorted.filter(it => it.note || it.strong).map(it => (
            <li key={it.symbol} className="flex gap-1.5">
              <span className="shrink-0 font-mono text-muted">{it.code}</span>
              <span className={cn(it.status === 'warn' ? 'text-warning' : 'text-secondary')}>
                {it.note ?? '高溢价=强势, 不过滤'}
              </span>
            </li>
          ))}
          {sorted.every(it => !it.note && !it.strong) && (
            <li className="text-muted">本池无告警或强势豁免标的</li>
          )}
        </ul>
        <div className="mt-2 border-t border-border/60 pt-1.5">
          <span className="font-medium text-foreground">规则口径 (只读)</span>
          <span className="ml-1">
            溢价阈值 10% · 告警名单 160723/513100 · 强势豁免 513310/501225 ·
            回测依据: 2026-08-07 两轮 swarm gate=PASS (基线 CAGR 46.64% → 定稿 52.74%)。
            规则变更可在 ⚙️配置 中调整 (存 preferences)。
          </span>
        </div>
      </div>

      {/* 动量面板: 候选池 + 策略参数 (与 14:50 实盘信号同口径, 只读) */}
      <div className="rounded-card border border-border bg-surface/80 p-2.5 text-xs">
        <div className="mb-1.5 flex items-center justify-between">
          <span className="font-medium text-foreground">动量候选池 (斜率 ≥ {p.slope_min} 入池, 按斜率降序)</span>
          <span className="font-mono text-[11px] text-muted">
            {pool.length > 0 ? `共 ${pool.length} 只 · 第1名 ${pool[0].name ?? pool[0].code}` : '空仓 (无标的达标)'}
          </span>
        </div>
        {pool.length === 0 ? (
          <div className="text-[11px] text-muted">
            无 ETF 斜率 ≥ {p.slope_min} — 对应 14:50 信号脚本的「空仓等待」
          </div>
        ) : (
          <div className="flex flex-wrap gap-1.5">
            {pool.map(x => (
              <span key={x.code}
                className={cn('rounded border px-1.5 py-0.5 font-mono text-[11px]',
                  x.rank === 1 ? 'border-accent bg-accent/10 text-accent' : 'border-border text-secondary')}>
                {x.rank === 1 ? '🥇' : `#${x.rank}`} {x.code} {x.slope != null ? x.slope.toFixed(3) : '—'}
                {x.rank === 1 && x.slope != null && x.slope > p.slope_max_buy && ' 过热不追'}
              </span>
            ))}
          </div>
        )}
        <div className="mt-2 grid grid-cols-2 gap-x-3 gap-y-0.5 text-[11px] text-muted sm:grid-cols-3">
          <span>斜率窗口 {p.slope_period} 日 (加权回归)</span>
          <span>门槛 {p.slope_min} · 买入上限 {p.slope_max_buy}</span>
          <span>ATR{p.atr_period} × {p.atr_multiplier} 止损</span>
          <span>止损保底 成本×{p.atr_min_stop}</span>
          <span>跌出前 {p.top_n} 名切换</span>
          <span>第1名差距 &gt; {Math.round(p.rank_gap_switch * 100)}% 切换</span>
        </div>
        <div className="mt-1.5 text-[11px] text-muted/80">
          口径与 14:50 实盘信号脚本 s10_live_signal.py 一致 (日K=本地 kline_etf_daily, 盘中用现价替换最后一根收盘) · 只读展示, 不参与溢价告警
        </div>
      </div>

      {/* 个股详情 Dialog */}
      <StockPreviewDialog
        symbol={preview?.symbol ?? null}
        name={preview?.name}
        onClose={() => setPreview(null)}
      />

      {/* ⚙️ 池配置 Dialog */}
      {cfgOpen && cfg && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={() => setCfgOpen(false)}>
          <div className="w-full max-w-lg rounded-card border border-border bg-surface p-4 shadow-2xl" onClick={e => e.stopPropagation()}>
            <h2 className="mb-3 text-sm font-semibold text-foreground">S10 监控配置</h2>
            <div className="mb-3">
              <div className="mb-1 text-xs font-medium text-foreground">监控成分 (从 AxData 净值表 ETF 中勾选)</div>
              <div className="grid max-h-44 grid-cols-2 gap-1 overflow-y-auto rounded border border-border p-2">
                {cfg.available_etfs.map(code => (
                  <label key={code} className="flex cursor-pointer items-center gap-1.5 text-xs text-secondary">
                    <input type="checkbox" checked={cfg.pool.includes(code)} onChange={() => setCfg({...cfg, pool: toggle(cfg.pool, code)})} />
                    <span className="font-mono">{code}</span>
                  </label>
                ))}
              </div>
            </div>
            <div className="mb-3 flex items-center gap-2 text-xs">
              <span className="text-foreground">告警阈值</span>
              <input type="number" step="0.5" min="1" max="50" value={cfg.threshold}
                onChange={e => setCfg({...cfg, threshold: Number(e.target.value)})}
                className="w-20 rounded border border-border bg-base px-2 py-1 font-mono text-foreground" />
              <span className="text-muted">%</span>
            </div>
            <div className="mb-3">
              <div className="mb-1 text-xs font-medium text-foreground">⚠️ 告警名单 (越阈值提示+胜率)</div>
              <div className="flex flex-wrap gap-1.5">
                {cfg.pool.map(code => (
                  <button key={code} onClick={() => setCfg({...cfg, warn: toggle(cfg.warn, code)})}
                    className={cn('rounded px-1.5 py-0.5 font-mono text-[11px] border', cfg.warn.includes(code) ? 'border-warning bg-warning/10 text-warning' : 'border-border text-muted')}>
                    {code}
                  </button>
                ))}
              </div>
            </div>
            <div className="mb-4">
              <div className="mb-1 text-xs font-medium text-foreground">🟢 强势豁免 (高溢价不告警)</div>
              <div className="flex flex-wrap gap-1.5">
                {cfg.pool.map(code => (
                  <button key={code} onClick={() => setCfg({...cfg, strong: toggle(cfg.strong, code)})}
                    className={cn('rounded px-1.5 py-0.5 font-mono text-[11px] border', cfg.strong.includes(code) ? 'border-bull bg-bull/10 text-bull' : 'border-border text-muted')}>
                    {code}
                  </button>
                ))}
              </div>
            </div>
            <div className="flex justify-end gap-2">
              <button onClick={() => setCfgOpen(false)} className="rounded-btn border border-border px-3 py-1 text-xs text-secondary hover:bg-elevated">取消</button>
              <button onClick={saveCfg} disabled={cfgSaving} className="rounded-btn bg-accent px-3 py-1 text-xs text-white hover:opacity-90 disabled:opacity-50">
                {cfgSaving ? '保存中…' : '保存'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* 📋 历史 Dialog */}
      {histOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={() => setHistOpen(false)}>
          <div className="w-full max-w-lg max-h-[70vh] overflow-hidden rounded-card border border-border bg-surface p-4 shadow-2xl flex flex-col" onClick={e => e.stopPropagation()}>
            <h2 className="mb-3 text-sm font-semibold text-foreground">溢价触发历史 ({hist?.total ?? 0} 条)</h2>
            <div className="min-h-0 flex-1 overflow-y-auto">
              {(hist?.events ?? []).length === 0 && <div className="text-xs text-muted">暂无事件 — 盘中越过 10% 阈值时自动记录</div>}
              <table className="w-full text-xs">
                <tbody>
                  {(hist?.events ?? []).map((ev, i) => (
                    <tr key={i} className="border-b border-border/30">
                      <td className="py-1 font-mono text-muted">{ev.ts.replace('T', ' ')}</td>
                      <td className="py-1 font-mono text-foreground">{ev.code}</td>
                      <td className={cn('py-1', ev.event === 'enter_warn' ? 'text-warning' : 'text-bull')}>
                        {ev.event === 'enter_warn' ? '⚠️ 越入告警' : '✓ 退出告警'}
                      </td>
                      <td className="py-1 font-mono text-secondary">{ev.premium_pct != null ? ev.premium_pct.toFixed(2) + '%' : '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <button onClick={() => setHistOpen(false)} className="mt-3 self-end rounded-btn border border-border px-3 py-1 text-xs text-secondary hover:bg-elevated">关闭</button>
          </div>
        </div>
      )}
    </div>
  )
}
