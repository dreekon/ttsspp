import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Sparkles, X } from 'lucide-react'
import { Modal } from '@/components/Modal'
import { toast } from '@/components/Toast'
import { api, type MiningAvailability, type MiningBudgetProfile } from '@/lib/api'
import { startAutoMining } from '@/lib/miningTask'
import { QK } from '@/lib/queryKeys'

const INPUT_CLS = 'h-8 w-full rounded-input border border-border bg-surface px-2.5 text-xs text-foreground focus:border-accent focus:outline-none'

function isoDaysAgo(days: number) {
  const value = new Date()
  value.setDate(value.getDate() - days)
  return value.toISOString().slice(0, 10)
}

/** 按本地时区取今天 (toISOString 是 UTC, 会差一天)。 */
function todayIso() {
  return isoDaysAgo(0)
}

type DateRangeStart = { auto: true } | { auto: false; value: string }

const PROFILE_ORDER: MiningBudgetProfile[] = ['exploratory', 'balanced', 'strict']
const PROFILE_LABELS: Record<MiningBudgetProfile, string> = {
  exploratory: '探索',
  balanced: '均衡',
  strict: '严格',
}
const PROFILE_HINTS: Record<MiningBudgetProfile, string> = {
  exploratory: '门槛最低 · 只能存为待定候选',
  balanced: '门槛适中 · 推荐',
  strict: '门槛最高 · 样本要求最严',
}

/** 自动挖掘入口弹窗: L1 全量统计筛选 → 达标因子池 → 嵌套样本外组合挖掘。 */
export function AutoMiningDialog({
  onClose,
  defaultAssetType = 'stock',
}: {
  onClose: () => void
  defaultAssetType?: 'stock' | 'etf'
}) {
  const navigate = useNavigate()
  const [assetType, setAssetType] = useState<'stock' | 'etf'>(defaultAssetType)
  const [profile, setProfile] = useState<MiningBudgetProfile>('balanced')
  const [profileTouched, setProfileTouched] = useState(false)
  // 开始日不再写死自然日窗口: 由后端按档位所需「交易日」数从结束日倒推 (suggested_start)。
  // 用户手动改过开始日 / 结束日后停止自动跟随。
  const [start, setStart] = useState<DateRangeStart>({ auto: true })
  const [end, setEnd] = useState(todayIso())

  // 三档可用性: 数据交易日 vs 各档所需; 自动模式下的开始日取当前档的 suggested_start
  const manualStart = start.auto ? '' : start.value
  const availabilityArgs = {
    assetType,
    start: manualStart || undefined,
    end: end || undefined,
  } as const
  const exploratoryQuery = useQuery({
    queryKey: QK.miningAvailability(assetType, 'exploratory', manualStart, end),
    queryFn: () => api.miningAvailability({ ...availabilityArgs, budgetProfile: 'exploratory' }),
    staleTime: 30_000,
  })
  const balancedQuery = useQuery({
    queryKey: QK.miningAvailability(assetType, 'balanced', manualStart, end),
    queryFn: () => api.miningAvailability({ ...availabilityArgs, budgetProfile: 'balanced' }),
    staleTime: 30_000,
  })
  const strictQuery = useQuery({
    queryKey: QK.miningAvailability(assetType, 'strict', manualStart, end),
    queryFn: () => api.miningAvailability({ ...availabilityArgs, budgetProfile: 'strict' }),
    staleTime: 30_000,
  })
  const availability: Partial<Record<MiningBudgetProfile, MiningAvailability>> = {
    exploratory: exploratoryQuery.data,
    balanced: balancedQuery.data,
    strict: strictQuery.data,
  }
  const profileAvailability = availability[profile]
  const bars = profileAvailability?.trading_bars ?? exploratoryQuery.data?.trading_bars ?? balancedQuery.data?.trading_bars ?? strictQuery.data?.trading_bars ?? null
  const currentAvailable = profileAvailability?.eligible ?? null
  // 自动模式的开始日 = 当前档「从结束日按交易日倒推 required_bars」的建议值
  const autoStart = profileAvailability?.suggested_start ?? null
  const effectiveStart = start.auto ? autoStart ?? '' : start.value

  useEffect(() => {
    if (profileTouched) return
    // 默认档 (均衡) 数据不足且存在可用档 → 自动降级一次 (用户手动改过则不再干预)。
    // 三档可用性是独立请求: 依赖须覆盖全部三档, 否则 balanced 先到、可用档后到时会错过降级。
    // 自动模式的开始日会随后按新档重算, 所以这里降的是「档位」而不是「把日期往回拽」。
    if (availability.balanced && !availability.balanced.eligible) {
      const fallback = PROFILE_ORDER.filter(p => availability[p]?.eligible).pop()
      if (fallback && fallback !== profile) {
        setProfile(fallback)
        toast(`本地历史不够「均衡」档 (需 ${availability.balanced.required_bars} 个交易日)，已自动切到「${PROFILE_LABELS[fallback]}」档`)
      }
    }
  }, [availability.exploratory, availability.balanced, availability.strict, profile, profileTouched])

  const submitAutoMining = () => {
    // L1 全量筛选在后端要跑几分钟: 模块级任务提交后本弹窗立刻关闭,
    // 进度/结果由挖掘页的 RunStatus + SSE 呈现 (含 0 达标原因分布)。
    void startAutoMining({
      asset_type: assetType,
      budget_profile: profile,
      start: effectiveStart || null,
      end: end || null,
    })
    toast('已提交自动挖掘：正在后台筛选因子，可离开本页，进度见「发现 · 挖掘工作台」', 'success')
    onClose()
    navigate('/factors?tab=discover&view=mining')
  }

  return (
    <Modal
      onClose={onClose}
      labelledBy="auto-mining-title"
      panelClassName="flex max-h-[86vh] w-[92vw] max-w-md flex-col overflow-hidden border border-border bg-surface shadow-xl rounded-card"
    >
      <div className="flex items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 shrink-0 text-accent" />
            <span id="auto-mining-title" className="text-sm font-semibold text-foreground">自动挖掘达标组合</span>
          </div>
          <p className="mt-1 text-[11px] leading-relaxed text-muted">
            不用挑因子：先全量统计筛选（|t|≥2、q≤0.1、IC/IR 达标），再用达标池做相关性去重 → 组合搜索 → 嵌套样本外验证。结果里能看到哪些因子/组合达标、不达标的差在哪。
          </p>
        </div>
        <button type="button" onClick={onClose} aria-label="关闭" className="inline-flex h-8 w-8 shrink-0 items-center justify-center text-muted transition-colors hover:text-foreground">
          <X className="h-4 w-4" />
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto px-4 py-3">
        <div className="space-y-3">
          <div>
            <div className="mb-1 text-[10px] text-muted">资产</div>
            <div className="inline-flex rounded-btn border border-border bg-surface/80 p-0.5">
              {(['stock', 'etf'] as const).map(value => (
                <button
                  key={value}
                  type="button"
                  onClick={() => setAssetType(value)}
                  className={`h-7 rounded-[5px] px-3 text-[11px] font-medium transition-colors ${assetType === value ? 'bg-accent text-white' : 'text-secondary hover:text-foreground'}`}
                >
                  {value === 'stock' ? '股票' : 'ETF'}
                </button>
              ))}
            </div>
          </div>
          <label className="block">
            <span className="mb-1 block text-[10px] text-muted">验证档位（决定筛选门槛与样本要求）</span>
            <select
              value={profile}
              onChange={event => { setProfileTouched(true); setProfile(event.target.value as MiningBudgetProfile) }}
              className={INPUT_CLS}
            >
              {PROFILE_ORDER.map(value => {
                const info = availability[value]
                const mark = info == null ? '' : info.eligible ? ' ✓' : ` · 需 ${info.required_bars} 日`
                return (
                  <option key={value} value={value}>
                    {PROFILE_LABELS[value]} · {PROFILE_HINTS[value]}{mark}
                  </option>
                )
              })}
            </select>
          </label>
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="mb-1 flex items-center gap-1 text-[10px] text-muted">
                开始
                {start.auto && <span className="rounded-[3px] bg-accent/10 px-1 text-[9px] text-accent">自动</span>}
              </span>
              <input
                type="date"
                value={effectiveStart}
                onChange={event => setStart({ auto: false, value: event.target.value })}
                className={INPUT_CLS}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-[10px] text-muted">结束</span>
              <input
                type="date"
                value={end}
                onChange={event => { setStart({ auto: true }); setEnd(event.target.value) }}
                className={INPUT_CLS}
              />
            </label>
          </div>
          {profileAvailability && (
            <div className="text-[10px] leading-relaxed text-muted">
              当前范围 {bars} 个交易日；「{PROFILE_LABELS[profile]}」档需 {profileAvailability.required_bars} 日、可生成 {profileAvailability.outer_folds}/{profileAvailability.required_outer_folds} 个 outer folds。
              {start.auto ? '开始日已按档位自动从结束日按交易日倒推。' : ''}
            </div>
          )}
          {currentAvailable === false && profileAvailability && (
            <div className="rounded-btn border border-danger/40 bg-danger/5 px-3 py-2 text-[11px] leading-relaxed text-danger">
              {profileAvailability.suggested_start && autoStart && start.auto === false && start.value !== autoStart ? (
                <>
                  当前区间 {bars} 个交易日，不够「{PROFILE_LABELS[profile]}」档（需 {profileAvailability.required_bars} 日）。
                  <button type="button" className="ml-1 underline underline-offset-2" onClick={() => setStart({ auto: true })}>
                    使用建议开始日 {autoStart}
                  </button>
                </>
              ) : (
                <>
                  本地历史数据不足：从最早可用日 {profileAvailability.available_start ?? '—'} 到 {profileAvailability.available_end ?? '—'} 只有 {bars} 个交易日，
                  「{PROFILE_LABELS[profile]}」档需 {profileAvailability.required_bars} 日。请改用「探索」档，或在数据页补充更早的历史行情后重试。
                </>
              )}
            </div>
          )}
          <p className="text-[10px] leading-relaxed text-muted">
            点击后立即转入「挖掘」页：第一步全量筛选（近一年窗口，约 1-3 分钟）在后台运行，可随意切换页面；筛选完成后挖掘任务自动开跑，结果在「最近运行」查看。
          </p>
        </div>
      </div>

      <div className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
        <button
          type="button"
          onClick={submitAutoMining}
          disabled={!effectiveStart || !end || effectiveStart > end || currentAvailable === false}
          className="inline-flex items-center gap-1.5 rounded-btn bg-accent px-3 py-1.5 text-xs font-medium text-white transition-colors hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <Sparkles className="h-3.5 w-3.5" />
          开始自动挖掘
        </button>
      </div>
    </Modal>
  )
}
