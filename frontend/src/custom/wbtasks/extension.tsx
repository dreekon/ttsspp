/**
 * 定时任务报告看板 — 二开前端扩展 (L2, 单文件即完整扩展)。
 *
 * 数据流: WorkBuddy 定时任务完成 → POST /api/wb/tasks → 落盘 JSONL
 *        → 本页轮询 GET 拉取 (30s + 窗口聚焦) → 左树导航 + 右侧阅读。
 *
 * 版式: 左「报告树」(交易日 → 当日报告) + 右「章节目录 + 正文」。
 *   - 树负责跨天跳转, 目录负责长报告内跳章节, 两层导航职责分离。
 *   - 正文按标题/分段标记切块渲染, 目录点击滚动定位, 不再需要二层展开。
 *   - 顶部从报告正文里抽取情绪指标渲染成指标条 (纯正则, 抽不到就不显示)。
 *
 * 本文件即完整扩展 (页面组件 + 路由 + 导航注册), 不修改 router.tsx /
 * Layout.tsx: 删除本目录即整体卸载, 页面从菜单与路由一并消失。
 */

import { useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import {
  CheckCircle2,
  XCircle,
  Clock,
  Inbox,
  RefreshCw,
  ClipboardList,
  ChevronDown,
  ChevronRight,
  Download,
  Gauge,
} from 'lucide-react'
import { MarkdownRenderer } from '@/components/financials/MarkdownRenderer'
import { cn } from '@/lib/cn'
import { QK } from '@/lib/queryKeys'
import { api, type WbTask } from '@/lib/api'
import type { FrontendExtension } from '@/extensions/types'

// ────────────────────────────── 工具 ──────────────────────────────

const cardCls = 'rounded-card border border-border bg-surface/80'
const WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
const pad = (n: number) => String(n).padStart(2, '0')

const fmtHM = (ts: number) => {
  const d = new Date(ts)
  return `${pad(d.getHours())}:${pad(d.getMinutes())}`
}
const dayKey = (ts: number) => {
  const d = new Date(ts)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
const fmtDay = (key: string) => {
  const [y, m, d] = key.split('-').map(Number)
  return `${pad(m)}/${pad(d)} · ${WEEK[new Date(y, m - 1, d).getDay()]}`
}

/** 从任务名推断所处时段 */
function taskKind(name: string): string {
  if (/竞价|每日财经|盘前/.test(name)) return '盘前'
  if (/午间|盘中/.test(name)) return '盘中'
  if (/收盘|晚间|新闻/.test(name)) return '盘后'
  if (/复盘|日报/.test(name)) return '复盘'
  return '其他'
}

/** 剥掉脚本跑批留下的机器标记 */
function stripNoise(s: string): string {
  return s
    .replace(/^=+.*(开始|结束).*=+$/gm, '')
    .replace(/^-{3,}\s*[^-]*\s*-{3,}$/gm, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

/** 报告首行标题: 去标记后第一行有实义的文字 */
function pickTitle(s: string): string {
  for (const line of stripNoise(s).split('\n')) {
    const t = line.replace(/^#{1,6}\s*/, '').trim()
    // 跳过纯分隔线 / 纯符号行
    if (!t || /^[-=_*\s]+$/.test(t)) continue
    if (/^(板块复盘|交易复盘)$/.test(t)) continue
    return t.slice(0, 80)
  }
  return '（无标题）'
}

type Metric = { label: string; value: string; tone?: 'up' | 'down' }

/** 从正文里抽取情绪指标 (抽不到就返回空数组) */
function extractMetrics(s: string): Metric[] {
  const out: Metric[] = []
  const mood = s.match(/情绪[^\n]*?[:：]\s*涨停\s*(\d+)\s*跌停\s*(\d+)\s*炸板\s*(\d+)\s*强势股\s*(\d+)/)
  if (mood) {
    out.push({ label: '涨停', value: mood[1], tone: 'up' })
    out.push({ label: '跌停', value: mood[2], tone: 'down' })
    out.push({ label: '炸板', value: mood[3] })
    out.push({ label: '强势股', value: mood[4] })
  }
  const ratio = s.match(/涨跌比[^\n]*?[:：]\s*([\d]+[:：][\d]+)/)
  if (ratio) out.push({ label: '涨跌比', value: ratio[1].replace('：', ':') })
  const margin = s.match(/两融余额\s*[:：]\s*([\d,]+)\s*亿/)
  if (margin) out.push({ label: '两融余额', value: `${margin[1]} 亿` })
  return out
}

type Block = { title: string; body: string; anchor: string }

/**
 * 正文切块: 优先按 markdown 标题切; 脚本型报告按分段标记行切。
 * 每块带一个 anchor, 目录点击时滚动定位。
 */
function splitBlocks(raw: string): Block[] {
  const text = stripNoise(raw)
  const lines = text.split('\n')

  // 1) markdown 标题
  if (lines.some((l) => /^#{1,3}\s+\S/.test(l))) {
    const blocks: Block[] = []
    let cur: { title: string; body: string[] } | null = null
    for (const line of lines) {
      const h = line.match(/^#{1,3}\s+(.+?)\s*$/)
      if (h) {
        if (cur) blocks.push({ title: cur.title, body: cur.body.join('\n'), anchor: '' })
        cur = { title: h[1].trim(), body: [] }
      } else if (cur) {
        cur.body.push(line)
      }
    }
    if (cur) blocks.push({ title: cur.title, body: cur.body.join('\n'), anchor: '' })
    return blocks
      .filter((b) => b.title)
      .map((b, i) => ({ ...b, anchor: `wbrep-b${i}` }))
  }

  // 2) 脚本型: 按 "🏆 / 📰 / 💼" 之类的小节标记行切
  const MARK = /^[^0-9A-Za-z\u4e00-\u9fa5\s]\s*\S/
  const blocks: Block[] = []
  let cur: { title: string; body: string[] } | null = null
  for (const line of lines) {
    if (MARK.test(line) && line.trim().length <= 40) {
      if (cur) blocks.push({ title: cur.title, body: cur.body.join('\n'), anchor: '' })
      // 标题只取到第一个分隔符 (冒号/括号), 并截断, 避免整行挤进目录
      const t = line
        .replace(/^[^0-9A-Za-z\u4e00-\u9fa5\s]\s*/, '')
        .split(/[:：(（]/)[0]
        .trim()
        .slice(0, 18)
      cur = { title: t, body: [] }
    } else if (cur) {
      cur.body.push(line)
    }
  }
  if (cur) blocks.push({ title: cur.title, body: cur.body.join('\n'), anchor: '' })
  return blocks
    .filter((b) => b.title && b.body.trim())
    .map((b, i) => ({ ...b, anchor: `wbrep-b${i}` }))
}

// ────────────────────────────── 小组件 ──────────────────────────────

function StatCard({ label, value, note, tone }: { label: string; value: string; note?: string; tone?: 'ok' | 'fail' }) {
  const color = tone === 'ok' ? 'text-emerald-500' : tone === 'fail' ? 'text-red-500' : 'text-foreground'
  return (
    <div className={cn(cardCls, 'p-3')}>
      <div className="text-[10px] text-muted">{label}</div>
      <div className={cn('mt-1 font-mono text-2xl font-bold tabular-nums', color)}>{value}</div>
      {note && <div className="mt-0.5 text-[10px] text-muted">{note}</div>}
    </div>
  )
}

function StatusDot({ ok }: { ok: boolean }) {
  return <span className={cn('inline-block h-1.5 w-1.5 shrink-0 rounded-full', ok ? 'bg-emerald-500' : 'bg-red-500')} />
}

/** 上报方 → 简写 / 全称 / 配色; 未知来源兜底展示原值 */
const AUTHOR_META: Record<string, { short: string; label: string; cls: string }> = {
  workbuddy: { short: 'WB', label: 'WorkBuddy', cls: 'border-violet-500/30 bg-violet-500/10 text-violet-400' },
  tsp: { short: 'TSP', label: 'TSP', cls: 'border-sky-500/30 bg-sky-500/10 text-sky-400' },
  'tsp-cron': { short: 'CRON', label: 'TSP-Cron', cls: 'border-emerald-500/30 bg-emerald-500/10 text-emerald-400' },
  hermes: { short: 'HM', label: 'Hermes', cls: 'border-amber-500/30 bg-amber-500/10 text-amber-400' },
  dsh: { short: 'DSH', label: 'DSH', cls: 'border-teal-500/30 bg-teal-500/10 text-teal-400' },
}

function authorMeta(a?: string) {
  const key = (a || 'unknown').trim().toLowerCase()
  const hit = AUTHOR_META[key]
  if (hit) return hit
  return {
    short: key === 'unknown' ? '?' : key.slice(0, 4).toUpperCase(),
    label: (a || '').trim() || '未知来源',
    cls: 'border-border bg-elevated text-secondary',
  }
}

/** 上报方标签 — 看板上区分是谁产出的这份报告 */
function AuthorTag({ name, compact }: { name?: string; compact?: boolean }) {
  const m = authorMeta(name)
  return (
    <span
      className={cn(
        'inline-flex shrink-0 items-center rounded-full border px-1.5 py-0.5 text-[9px] font-medium leading-none',
        m.cls,
      )}
      title={`上报方：${m.label}`}
    >
      {compact ? m.short : m.label}
    </span>
  )
}

/** 正文块: 挂 anchor 供目录定位 */
function BodyBlock({ block }: { block: Block }) {
  const ref = useRef<HTMLDivElement>(null)
  return (
    <section id={block.anchor} ref={ref} className="scroll-mt-4">
      <h3 className="mb-2 text-xs font-semibold text-foreground">{block.title}</h3>
      <div className="text-xs leading-relaxed text-secondary">
        <MarkdownRenderer content={block.body} />
      </div>
    </section>
  )
}

// ────────────────────────────── 主页面 ──────────────────────────────

export function WbTasks() {
  const [statusFilter, setStatusFilter] = useState<'all' | 'ok' | 'fail'>('all')
  const [dayFilter, setDayFilter] = useState<string>('all')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})

  const { data, isFetching, refetch, dataUpdatedAt } = useQuery({
    queryKey: QK.wbTasks,
    queryFn: () => api.wbTasks({ limit: 300 }),
    refetchInterval: 30_000,      // 30s 轮询: 报告粒度到分钟级, 够用且能补拉断线遗漏
    refetchOnWindowFocus: true,   // 切回窗口立即校准
  })

  const tasks = useMemo(() => data?.tasks ?? [], [data])

  const [authorFilter, setAuthorFilter] = useState<string>('all')

  // 上报方分布 (用于筛选条)
  const authors = useMemo(() => {
    const m = new Map<string, number>()
    for (const t of tasks) {
      const k = (t.author || 'unknown').toLowerCase()
      m.set(k, (m.get(k) ?? 0) + 1)
    }
    return [...m.entries()].sort((a, b) => b[1] - a[1])
  }, [tasks])

  // 按状态 + 上报方过滤后的任务
  // 复盘类任务一律不进看板: 日复盘/周复盘统一在「AI 复盘」页的历史列表里看。
  // 历史数据里那批"板块复盘/交易复盘"报告留在 JSONL 里不删, 只是不在此处展示。
  const visible = useMemo(
    () =>
      tasks.filter(
        (t) =>
          (statusFilter === 'all' || t.status === statusFilter) &&
          (authorFilter === 'all' || (t.author || 'unknown').toLowerCase() === authorFilter) &&
          !/复盘/.test(t.task || ''),
      ),
    [tasks, statusFilter, authorFilter],
  )

  // 按交易日分组 (倒序)
  const days = useMemo(() => {
    const map = new Map<string, WbTask[]>()
    for (const t of visible) {
      const k = dayKey(t.ts)
      const arr = map.get(k)
      if (arr) arr.push(t)
      else map.set(k, [t])
    }
    return [...map.entries()]
      .sort((a, b) => (a[0] < b[0] ? 1 : -1))
      .map(([key, items]) => ({ key, items: [...items].sort((a, b) => b.ts - a.ts) }))
  }, [visible])

  const shownDays = useMemo(
    () => (dayFilter === 'all' ? days : days.filter((d) => d.key === dayFilter)),
    [days, dayFilter],
  )

  // 默认选中最新的那份
  const selected = useMemo(() => {
    if (selectedId) {
      const hit = tasks.find((t) => `${t.task}-${t.ts}` === selectedId)
      if (hit) return hit
    }
    return days[0]?.items[0] ?? null
  }, [selectedId, tasks, days])

  const selectedKey = selected ? `${selected.task}-${selected.ts}` : null

  const stats = useMemo(() => {
    const ok = tasks.filter((t) => t.status === 'ok').length
    const fail = tasks.filter((t) => t.status === 'fail').length
    const start = new Date()
    start.setHours(0, 0, 0, 0)
    const today = tasks.filter((t) => t.ts >= start.getTime()).length
    const rate = ok + fail > 0 ? ((ok / (ok + fail)) * 100).toFixed(1) : '—'
    return { total: data?.total ?? tasks.length, ok, fail, today, rate, dayCount: days.length }
  }, [tasks, data, days])

  const blocks = useMemo(() => (selected ? splitBlocks(selected.content ?? '') : []), [selected])
  const metrics = useMemo(() => (selected ? extractMetrics(selected.content ?? '') : []), [selected])

  const updatedAt = dataUpdatedAt ? fmtHM(dataUpdatedAt) : '—'

  return (
    <div className="mx-auto max-w-[1440px] space-y-4 px-4 py-5">
      {/* ── 页头 ── */}
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-lg font-bold text-foreground">任务报告</h1>
          <div className="mt-1 text-xs text-muted">
            交易日定时产出 · 共 {stats.total} 份 · 覆盖 {stats.dayCount} 个交易日 · 最近更新 {updatedAt}
          </div>
        </div>
        <div className="flex items-center gap-2">
          <button
            onClick={() => {
              const blob = new Blob([JSON.stringify(tasks, null, 2)], { type: 'application/json' })
              const url = URL.createObjectURL(blob)
              const a = document.createElement('a')
              a.href = url
              a.download = `wb-tasks-${dayKey(Date.now())}.json`
              a.click()
              URL.revokeObjectURL(url)
            }}
            className="inline-flex h-8 items-center gap-1.5 rounded-btn border border-border bg-surface px-3 text-xs text-secondary transition-colors hover:text-foreground"
          >
            <Download size={13} />
            导出全部
          </button>
          <button
            onClick={() => refetch()}
            className="inline-flex h-8 items-center gap-1.5 rounded-btn bg-accent px-3 text-xs font-medium text-white transition-opacity hover:opacity-90"
          >
            <RefreshCw size={13} className={cn(isFetching && 'animate-spin')} />
            刷新数据
          </button>
        </div>
      </div>

      {/* ── 概览 ── */}
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <StatCard label="报告总数" value={String(stats.total)} note={`覆盖 ${stats.dayCount} 个交易日`} />
        <StatCard label="今日已跑" value={String(stats.today)} note="当日定时任务次数" />
        <StatCard label="成功" value={String(stats.ok)} note={`成功率 ${stats.rate}%`} tone="ok" />
        <StatCard label="失败" value={String(stats.fail)} note="需人工关注" tone="fail" />
      </div>

      {/* ── 筛选 ── */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1">
          <button
            onClick={() => setDayFilter('all')}
            className={cn(
              'rounded-btn px-2.5 py-1 text-xs transition-colors',
              dayFilter === 'all' ? 'bg-elevated font-medium text-foreground' : 'text-muted hover:text-foreground',
            )}
          >
            全部
          </button>
          {days.map((d) => (
            <button
              key={d.key}
              onClick={() => setDayFilter(d.key)}
              className={cn(
                'rounded-btn px-2.5 py-1 text-xs transition-colors',
                dayFilter === d.key ? 'bg-elevated font-medium text-foreground' : 'text-muted hover:text-foreground',
              )}
            >
              {fmtDay(d.key)}
            </button>
          ))}
        </div>
        <div className="inline-flex items-center gap-0.5 rounded-btn border border-border bg-base/70 p-0.5">
          {(['all', 'ok', 'fail'] as const).map((s) => (
            <button
              key={s}
              onClick={() => setStatusFilter(s)}
              className={cn(
                'rounded-full px-3 py-1 text-xs transition-all',
                statusFilter === s ? 'bg-accent text-white' : 'text-secondary hover:text-foreground',
              )}
            >
              {s === 'all' ? '全部' : s === 'ok' ? '成功' : '失败'}
            </button>
          ))}
        </div>
      </div>

      {/* ── 上报方筛选 ── */}
      {authors.length > 1 && (
        <div className="flex flex-wrap items-center gap-1">
          <span className="mr-1 text-[10px] text-muted">上报方</span>
          <button
            onClick={() => setAuthorFilter('all')}
            className={cn(
              'rounded-btn px-2 py-1 text-[11px] transition-colors',
              authorFilter === 'all' ? 'bg-elevated font-medium text-foreground' : 'text-muted hover:text-foreground',
            )}
          >
            全部 <span className="font-mono tabular-nums">{tasks.length}</span>
          </button>
          {authors.map(([a, n]) => (
            <button
              key={a}
              onClick={() => setAuthorFilter(a)}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-btn px-2 py-1 text-[11px] transition-colors',
                authorFilter === a ? 'bg-elevated font-medium text-foreground' : 'text-muted hover:text-foreground',
              )}
            >
              <AuthorTag name={a} compact />
              <span className="font-mono tabular-nums">{n}</span>
            </button>
          ))}
        </div>
      )}

      {/* ── 主从区 ── */}
      <div className="flex flex-col items-stretch gap-4 lg:flex-row">
        {/* 左: 报告树 */}
        <aside className={cn(cardCls, 'w-full shrink-0 p-3 lg:w-[276px]')}>
          <div className="mb-2 flex items-center justify-between">
            <span className="text-[11px] font-semibold text-muted">报告树</span>
            <span className="font-mono text-[10px] text-muted">{stats.total} 份</span>
          </div>
          <div className="space-y-0.5">
            {shownDays.length === 0 && <div className="px-2 py-4 text-center text-[11px] text-muted">无匹配报告</div>}
            {shownDays.map((d) => {
              const open = !collapsed[d.key]
              const fails = d.items.filter((t) => t.status !== 'ok').length
              return (
                <div key={d.key}>
                  <button
                    onClick={() => setCollapsed((c) => ({ ...c, [d.key]: !!open }))}
                    className="flex w-full items-center gap-2 rounded-btn px-2 py-1.5 text-left transition-colors hover:bg-elevated/60"
                  >
                    {open ? <ChevronDown size={13} className="shrink-0 text-muted" /> : <ChevronRight size={13} className="shrink-0 text-muted" />}
                    <span className={cn('text-xs', open ? 'font-semibold text-foreground' : 'text-secondary')}>{fmtDay(d.key)}</span>
                    <span className="ml-auto font-mono text-[10px] text-muted">
                      {d.items.length}
                      {fails > 0 && <span className="text-red-500"> · {fails}✗</span>}
                    </span>
                  </button>
                  {open &&
                    d.items.map((t) => {
                      const id = `${t.task}-${t.ts}`
                      const on = id === selectedKey
                      return (
                        <button
                          key={id}
                          onClick={() => setSelectedId(id)}
                          className={cn(
                            'flex w-full items-center gap-1.5 rounded-btn py-1 pl-7 pr-2 text-left transition-colors',
                            on ? 'bg-accent/12 font-medium text-accent' : 'text-secondary hover:bg-elevated/50 hover:text-foreground',
                          )}
                        >
                          <StatusDot ok={t.status === 'ok'} />
                          <span className="truncate font-mono text-[10px] tabular-nums text-muted">{fmtHM(t.ts)}</span>
                          <span className="truncate text-[11px]">{t.task}</span>
                          <span className="ml-auto flex shrink-0">
                            <AuthorTag name={t.author} compact />
                          </span>
                        </button>
                      )
                    })}
                </div>
              )
            })}
          </div>
        </aside>

        {/* 右: 阅读区 */}
        <div className={cn(cardCls, 'flex min-w-0 flex-1 flex-col')}>
          {!selected ? (
            <div className="px-4 py-16 text-center">
              <Inbox size={28} className="mx-auto text-muted" />
              <p className="mt-3 text-xs text-muted">暂无报告，任务完成后会自动出现在这里。</p>
            </div>
          ) : (
            <>
              {/* 报告头 */}
              <div className="border-b border-border px-4 py-3">
                <div className="flex flex-wrap items-center gap-2">
                  <AuthorTag name={selected.author} />
                  <span className="rounded-full bg-elevated px-2 py-0.5 text-[10px] text-secondary">
                    {selected.task} · {taskKind(selected.task)}
                  </span>
                  {selected.status === 'ok' ? (
                    <span className="inline-flex items-center gap-1 text-[10px] text-emerald-500">
                      <CheckCircle2 size={11} />
                      生成成功
                    </span>
                  ) : (
                    <span className="inline-flex items-center gap-1 text-[10px] text-red-500">
                      <XCircle size={11} />
                      执行失败
                    </span>
                  )}
                  <span className="inline-flex items-center gap-1 font-mono text-[10px] text-muted">
                    <Clock size={11} />
                    {fmtHM(selected.ts)}
                  </span>
                  <span className="ml-auto font-mono text-[10px] text-muted tabular-nums">
                    {(selected.content ?? '').length.toLocaleString()} 字符
                  </span>
                </div>
                <h2 className="mt-2 truncate text-base font-bold text-foreground">{pickTitle(selected.content ?? '')}</h2>
              </div>

              {/* 指标条 */}
              {metrics.length > 0 && (
                <div className="flex flex-wrap items-center gap-x-6 gap-y-2 border-b border-border bg-base/40 px-4 py-3">
                  <Gauge size={14} className="shrink-0 text-muted" />
                  {metrics.map((m) => (
                    <div key={m.label} className="flex items-baseline gap-1.5">
                      <span className="text-[10px] text-muted">{m.label}</span>
                      <span
                        className={cn(
                          'font-mono text-sm font-bold tabular-nums',
                          m.tone === 'up' ? 'text-red-500' : m.tone === 'down' ? 'text-emerald-500' : 'text-foreground',
                        )}
                      >
                        {m.value}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              {/* 目录 + 正文 */}
              <div className="flex min-h-0 flex-1 gap-4 p-4">
                {blocks.length > 1 && (
                  <nav className="hidden w-[132px] shrink-0 flex-col gap-0.5 lg:flex">
                    {blocks.map((b, i) => (
                      <button
                        key={b.anchor}
                        onClick={() => document.getElementById(b.anchor)?.scrollIntoView({ behavior: 'smooth', block: 'start' })}
                        className={cn(
                          'truncate rounded-btn px-2 py-1 text-left text-[11px] transition-colors',
                          i === 0 ? 'bg-elevated font-medium text-foreground' : 'text-muted hover:text-foreground',
                        )}
                        title={b.title}
                      >
                        {b.title}
                      </button>
                    ))}
                  </nav>
                )}
                <div className="min-w-0 flex-1 space-y-4 overflow-y-auto pr-1" style={{ maxHeight: 560 }}>
                  {/* 正文抬头: 标明上报方, 同一页多来源报告时一眼区分 */}
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-btn border border-border bg-base/40 px-2.5 py-1.5">
                    <span className="text-[10px] text-muted">上报方</span>
                    <AuthorTag name={selected.author} />
                    <span className="text-[10px] text-muted">·</span>
                    <span className="truncate text-[10px] text-secondary">{selected.task}</span>
                    <span className="ml-auto font-mono text-[10px] text-muted tabular-nums">
                      {fmtDay(dayKey(selected.ts))} {fmtHM(selected.ts)}
                    </span>
                  </div>
                  {blocks.length > 0 ? (
                    blocks.map((b) => <BodyBlock key={b.anchor} block={b} />)
                  ) : (
                    <div className="text-xs leading-relaxed text-secondary">
                      <MarkdownRenderer content={selected.content || '(空报告)'} />
                    </div>
                  )}
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}

// ── 扩展注册清单 — 本文件即完整扩展(组件+路由+导航), 单文件可整体摘除/导入 ──
const extension: FrontendExtension = {
  id: 'wbtasks.board',
  apiVersion: 1,
  routes: [{ id: 'wb-tasks', path: '/wb-tasks', component: WbTasks }],
  navigation: [{ id: 'wb-tasks', routeId: 'wb-tasks', label: '任务报告', icon: ClipboardList, order: 900 }],
}

export default extension
