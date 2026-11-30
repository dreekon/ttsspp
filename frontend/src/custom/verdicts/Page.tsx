import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Plus, Trash2, Check, X, MinusCircle, AlertCircle, Target, BellOff } from 'lucide-react'
import { api, type Verdict, type VerdictStatus, type VerdictType } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { cn } from '@/lib/cn'
import { PageHeader } from '@/components/PageHeader'
import { EmptyState } from '@/components/EmptyState'
import { Modal } from '@/components/Modal'
import { DatePicker } from '@/components/DatePicker'

const STATUS_META: Record<VerdictStatus, { label: string; cls: string }> = {
  pending: { label: '待判', cls: 'bg-secondary/10 text-secondary' },
  met: { label: '兑现', cls: 'bg-emerald-500/15 text-emerald-600' },
  broken: { label: '未兑现', cls: 'bg-rose-500/15 text-rose-600' },
  dropped: { label: '不再跟踪', cls: 'bg-muted/15 text-muted' },
}

const TYPE_META: Record<VerdictType, { label: string }> = {
  decision_point: { label: '裁决点' },
  falsifier: { label: '证伪条件' },
}

const DIR_LABEL: Record<string, string> = {
  up: '看多',
  down: '看空',
  flat: '中性',
}

function StatusBadge({ status }: { status: VerdictStatus }) {
  const m = STATUS_META[status]
  return (
    <span className={cn('inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium', m.cls)}>
      {m.label}
    </span>
  )
}

function OverdueTag({ verdict }: { verdict: Verdict }) {
  if (verdict.status !== 'pending' || !verdict.is_due) return null
  const days = verdict.overdue_days ?? 0
  if (verdict.reminded) {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-muted/15 px-2 py-0.5 text-xs font-medium text-muted">
        已提醒
      </span>
    )
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-amber-500/15 px-2 py-0.5 text-xs font-medium text-amber-600">
      <AlertCircle className="h-3 w-3" />
      {days === 0 ? '今日到期' : `已到期 ${days} 天`}
    </span>
  )
}

function emptyDraft() {
  return {
    symbol: '',
    name: '',
    type: 'decision_point' as VerdictType,
    statement: '',
    direction: 'flat' as 'up' | 'down' | 'flat',
    threshold: '' as string,
    due: '',
    thesis: '',
  }
}

export function Verdicts() {
  const qc = useQueryClient()
  const [creating, setCreating] = useState(false)
  const [draft, setDraft] = useState(emptyDraft())
  const [confirmId, setConfirmId] = useState<string | null>(null)

  const listQuery = useQuery({ queryKey: QK.verdicts, queryFn: api.verdictsList })
  const verdicts = listQuery.data?.verdicts ?? []

  const create = useMutation({
    mutationFn: api.verdictCreate,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.verdicts })
      setCreating(false)
      setDraft(emptyDraft())
    },
  })

  const resolve = useMutation({
    mutationFn: ({ id, status }: { id: string; status: VerdictStatus }) =>
      api.verdictResolve(id, status),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.verdicts }),
  })

  const remind = useMutation({
    mutationFn: (id: string) => api.verdictRemind(id),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.verdicts }),
  })

  const del = useMutation({
    mutationFn: api.verdictDelete,
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.verdicts }),
  })

  // 校准表：只统计非事后、非 pending、非 dropped 的判据
  // dropped = 不再跟踪，不应计入命中率分母（避免拉低命中率）
  const calibration = useMemo(() => {
    const rows = verdicts.filter(
      v => !v.after_market_lock && (v.status === 'met' || v.status === 'broken'),
    )
    const byType: Record<VerdictType, { met: number; broken: number; total: number }> = {
      decision_point: { met: 0, broken: 0, total: 0 },
      falsifier: { met: 0, broken: 0, total: 0 },
    }
    for (const v of rows) {
      const bucket = byType[v.type]
      bucket.total += 1
      if (v.status === 'met') bucket.met += 1
      else bucket.broken += 1
    }
    return byType
  }, [verdicts])

  const handleCreate = () => {
    const body: Parameters<typeof api.verdictCreate>[0] = {
      statement: draft.statement,
      due: draft.due,
      type: draft.type,
      direction: draft.direction,
      symbol: draft.symbol.trim() || null,
      name: draft.name.trim() || null,
      threshold: draft.threshold ? Number(draft.threshold) : null,
      thesis: draft.thesis.trim() || null,
    }
    create.mutate(body)
  }

  const sorted = useMemo(
    () =>
      [...verdicts].sort((a, b) => {
        // 待判的到期在前的排前面，再按写入时间
        const aPending = a.status === 'pending' ? 0 : 1
        const bPending = b.status === 'pending' ? 0 : 1
        if (aPending !== bPending) return aPending - bPending
        return (a.due || '').localeCompare(b.due || '')
      }),
    [verdicts],
  )

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        title="判据账本"
        subtitle="把 AI 复盘结论与策略信号落成可证伪记录：写下一句判据 + 截止交易日，到期手动判兑现 / 未兑现，累积成校准表"
      />

      <div className="min-h-0 flex-1 px-5 py-4">
        <div className="mx-auto max-w-5xl space-y-4">
          {/* 校准表 */}
          <div className="grid grid-cols-2 gap-3">
            {(Object.keys(TYPE_META) as VerdictType[]).map(type => {
              const c = calibration[type]
              const hit = c.total > 0 ? Math.round((c.met / c.total) * 100) : null
              return (
                <div key={type} className="rounded-lg border border-border bg-card p-4">
                  <div className="flex items-center justify-between">
                    <span className="flex items-center gap-1.5 text-sm text-secondary">
                      <Target className="h-4 w-4" />
                      {TYPE_META[type].label}
                    </span>
                    <span className="text-xs text-muted">近 60 日内非事后</span>
                  </div>
                  <div className="mt-2 flex items-baseline gap-2">
                    <span className="text-2xl font-semibold">
                      {hit === null ? '—' : `${hit}%`}
                    </span>
                    <span className="text-xs text-muted">
                      {c.met} 兑现 / {c.broken} 未兑现 / {c.total} 总
                    </span>
                  </div>
                </div>
              )
            })}
          </div>

          {/* 操作栏 */}
          <div className="flex items-center justify-between">
            <span className="text-sm text-secondary">共 {verdicts.length} 条判据</span>
            <button
              onClick={() => setCreating(true)}
              className="inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90"
            >
              <Plus className="h-4 w-4" />
              新建判据
            </button>
          </div>

          {/* 判据列表 */}
          {sorted.length === 0 ? (
            <EmptyState
              title="还没有判据"
              hint="写下一句可证伪的判断（如「三日不创新高则减仓」），到期后回来判它兑现没有"
            />
          ) : (
            <div className="space-y-2">
              {sorted.map(v => (
                <div
                  key={v.id}
                  className={cn(
                    'rounded-lg border border-border bg-card p-4',
                    v.status === 'pending' && v.is_due && 'border-amber-500/40',
                  )}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <StatusBadge status={v.status} />
                        <OverdueTag verdict={v} />
                        <span className="text-xs text-muted">{TYPE_META[v.type].label}</span>
                        {v.symbol && (
                          <span className="font-mono text-xs text-secondary">
                            {v.symbol}
                            {v.name ? ` ${v.name}` : ''}
                          </span>
                        )}
                        {v.after_market_lock && (
                          <span className="rounded bg-muted/15 px-1.5 py-0.5 text-xs text-muted">
                            事后
                          </span>
                        )}
                      </div>

                      <p className="mt-2 text-sm text-foreground">{v.statement}</p>

                      <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-muted">
                        <span>
                          截止 {v.due}
                          {v.effective_due && v.effective_due !== v.due && (
                            <span className="text-amber-500">（顺延至 {v.effective_due}）</span>
                          )}
                        </span>
                        {v.direction !== 'flat' && <span>{DIR_LABEL[v.direction]}</span>}
                        {v.threshold != null && <span>阈值 {v.threshold}</span>}
                        {v.thesis && (
                          <span className="truncate" title={v.thesis}>
                            关联：{v.thesis}
                          </span>
                        )}
                      </div>
                    </div>

                    {/* 操作区 */}
                    <div className="flex shrink-0 items-center gap-1">
                      {v.status === 'pending' && (
                        <>
                          <button
                            onClick={() => resolve.mutate({ id: v.id, status: 'met' })}
                            title="判兑现"
                            className="rounded p-1.5 text-emerald-500 hover:bg-emerald-500/10"
                          >
                            <Check className="h-4 w-4" />
                          </button>
                          <button
                            onClick={() => resolve.mutate({ id: v.id, status: 'broken' })}
                            title="判未兑现"
                            className="rounded p-1.5 text-rose-500 hover:bg-rose-500/10"
                          >
                            <X className="h-4 w-4" />
                          </button>
                          <button
                            onClick={() => resolve.mutate({ id: v.id, status: 'dropped' })}
                            title="不再跟踪"
                            className="rounded p-1.5 text-muted hover:bg-muted/10"
                          >
                            <MinusCircle className="h-4 w-4" />
                          </button>
                        </>
                      )}
                      {v.status === 'pending' && v.is_due && !v.reminded && (
                        <button
                          onClick={() => remind.mutate(v.id)}
                          title="标记已提醒，不再重复提示"
                          className="rounded p-1.5 text-amber-500 hover:bg-amber-500/10"
                        >
                          <BellOff className="h-4 w-4" />
                        </button>
                      )}
                      <button
                        onClick={() => {
                          if (confirmId === v.id) {
                            setConfirmId(null)
                            del.mutate(v.id)
                          } else {
                            setConfirmId(v.id)
                            setTimeout(() => setConfirmId(null), 3000)
                          }
                        }}
                        title={confirmId === v.id ? '再点一次确认删除' : '删除'}
                        className={cn(
                          'rounded p-1.5 text-muted hover:bg-rose-500/10 hover:text-rose-500',
                          confirmId === v.id && 'bg-rose-500/10 text-rose-500',
                        )}
                      >
                        <Trash2 className="h-4 w-4" />
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {/* 新建判据弹窗 */}
      {creating && (
        <Modal onClose={() => setCreating(false)}>
          <div className="space-y-3 p-1">
            <h2 className="text-base font-semibold text-foreground">新建判据</h2>
            <div>
              <label className="mb-1 block text-xs text-secondary">判据内容（自己写的一句话）</label>
              <textarea
                value={draft.statement}
                onChange={e => setDraft(d => ({ ...d, statement: e.target.value }))}
                rows={2}
                placeholder="如：三日不创新高则减仓"
                className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none focus:border-primary"
              />
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="mb-1 block text-xs text-secondary">类型</label>
                <select
                  value={draft.type}
                  onChange={e => setDraft(d => ({ ...d, type: e.target.value as VerdictType }))}
                  className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none"
                >
                  <option value="decision_point">裁决点（兑现 = 方向对）</option>
                  <option value="falsifier">证伪条件（兑现 = 到期没触发）</option>
                </select>
              </div>
              <div>
                <label className="mb-1 block text-xs text-secondary">方向</label>
                <select
                  value={draft.direction}
                  onChange={e => setDraft(d => ({ ...d, direction: e.target.value as 'up' | 'down' | 'flat' }))}
                  className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none"
                >
                  <option value="up">看多</option>
                  <option value="down">看空</option>
                  <option value="flat">中性</option>
                </select>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="mb-1 block text-xs text-secondary">标的代码（可选）</label>
                <input
                  value={draft.symbol}
                  onChange={e => setDraft(d => ({ ...d, symbol: e.target.value }))}
                  placeholder="603629.SH"
                  className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none focus:border-primary"
                />
              </div>
              <div>
                <label className="mb-1 block text-xs text-secondary">名称（可选）</label>
                <input
                  value={draft.name}
                  onChange={e => setDraft(d => ({ ...d, name: e.target.value }))}
                  placeholder="利通电子"
                  className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none focus:border-primary"
                />
              </div>
            </div>

            <div>
              <label className="mb-1 block text-xs text-secondary">截止交易日</label>
              <DatePicker value={draft.due} onChange={v => setDraft(d => ({ ...d, due: v }))} />
            </div>

            <div>
              <label className="mb-1 block text-xs text-secondary">阈值（可选）</label>
              <input
                value={draft.threshold}
                onChange={e => setDraft(d => ({ ...d, threshold: e.target.value }))}
                placeholder="如 92.7"
                type="number"
                step="any"
                className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none focus:border-primary"
              />
            </div>

            <div>
              <label className="mb-1 block text-xs text-secondary">关联结论（可选）</label>
              <textarea
                value={draft.thesis}
                onChange={e => setDraft(d => ({ ...d, thesis: e.target.value }))}
                rows={2}
                placeholder="关联的 AI 复盘结论 / 策略信号"
                className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm outline-none focus:border-primary"
              />
            </div>

            {create.isError && (
              <p className="text-sm text-rose-500">创建失败，请检查输入（判据内容与截止日为必填）</p>
            )}

            <div className="flex justify-end gap-2 pt-1">
              <button
                onClick={() => setCreating(false)}
                className="rounded-md border border-border px-3 py-1.5 text-sm text-secondary hover:bg-muted/10"
              >
                取消
              </button>
              <button
                onClick={handleCreate}
                disabled={!draft.statement.trim() || !draft.due || create.isPending}
                className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-40"
              >
                保存
              </button>
            </div>
          </div>
        </Modal>
      )}
    </div>
  )
}
