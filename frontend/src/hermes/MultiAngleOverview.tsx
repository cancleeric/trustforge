/**
 * MultiAngleOverview — 五角度綜合分析總覽元件 (#810).
 *
 * Desktop: table layout
 * Mobile: card layout (via CSS grid)
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { jobStateLabel, useHermesI18n } from './hermesI18n'
import type { MessageKey } from './hermesI18n'
import ConflictBadge from './ConflictBadge'
import type { AngleResult, MultiAngleReport } from '../lib/multiAngleEndpoints'
import {
  fetchMultiAngleReport,
  normalizeMultiAngleReport,
  submitMultiAngle,
} from '../lib/multiAngleEndpoints'
import { getAnalysisJob } from '../lib/endpoints'
import AnalysisReportView from '../components/AnalysisReportView'
import type { AnalyzeData } from '../lib/types'

const MODE_LABELS_ZH: Record<string, string> = {
  risk: '風險評估',
  sentiment: '市場情緒',
  fundamentals: '基本面',
  news: '新聞驗證',
  catalyst: '催化因素',
}

const MODE_LABELS_EN: Record<string, string> = {
  risk: 'Risk',
  sentiment: 'Sentiment',
  fundamentals: 'Fundamentals',
  news: 'News',
  catalyst: 'Catalyst',
}

const STATE_COLORS: Record<string, string> = {
  normal: '#22c55e',
  low_confidence: '#eab308',
  abstain: '#6b7280',
}

const DECISION_STATE_KEY: Record<string, string> = {
  normal: 'maDecisionNormal',
  low_confidence: 'maDecisionLowConf',
  abstain: 'maDecisionAbstain',
}

const CONSENSUS_KEY_MAP: Record<string, string> = {
  '偏多': 'maConsensusBullish',
  '偏空': 'maConsensusBearish',
  '中性': 'maConsensusNeutral',
  '分歧': 'maConsensusDivergent',
  '不明': 'maConsensusUnknown',
}

interface MultiAngleOverviewProps {
  coin: string
  snapshotId?: string
  onAngleClick?: (angle: AngleResult) => void
  emptyState?: ReactNode
}

export default function MultiAngleOverview({ coin, snapshotId, onAngleClick, emptyState }: MultiAngleOverviewProps) {
  const { t, locale } = useHermesI18n()
  const costHintId = useId()
  const modeLabels = locale === 'en' ? MODE_LABELS_EN : MODE_LABELS_ZH
  const [report, setReport] = useState<MultiAngleReport | null>(null)
  const [loading, setLoading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [expanded, setExpanded] = useState<{ jobId: string; data: AnalyzeData } | null>(null)
  const [jobStates, setJobStates] = useState<Record<string, { state: string; error?: string }>>({})
  const [submittedResult, setSubmittedResult] = useState<{
    snapshot_id: string
    job_ids: Record<string, string>
    coin: string
  } | null>(null)
  const generation = useRef(0)
  const submitLock = useRef(false)
  const timers = useRef(new Set<number>())
  const controller = useRef(new AbortController())

  const schedule = useCallback((callback: () => void, delay: number) => {
    const timer = window.setTimeout(() => {
      timers.current.delete(timer)
      callback()
    }, delay)
    timers.current.add(timer)
  }, [])

  useEffect(() => {
    generation.current += 1
    controller.current.abort()
    controller.current = new AbortController()
    const activeController = controller.current
    const activeTimers = timers.current
    submitLock.current = false
    setReport(null)
    setLoading(false)
    setSubmitting(false)
    setError(null)
    setJobStates({})
    setSubmittedResult(null)
    setExpanded(null)
    return () => {
      generation.current += 1
      activeController.abort()
      activeTimers.forEach(window.clearTimeout)
      activeTimers.clear()
    }
  }, [coin, snapshotId])

  const load = useCallback(async () => {
    const requestGeneration = generation.current
    setLoading(true)
    setError(null)
    try {
      const result = await fetchMultiAngleReport(coin, snapshotId, controller.current.signal)
      if (requestGeneration !== generation.current) return
      setReport(result.multi_angle ? normalizeMultiAngleReport(result.multi_angle) : null)
    } catch (reason) {
      if (requestGeneration !== generation.current) return
      setError(reason instanceof Error ? reason.message : t('maErrorLoad'))
    } finally {
      if (requestGeneration === generation.current) setLoading(false)
    }
  }, [coin, snapshotId, t])

  useEffect(() => { load() }, [load])

  const handleSubmit = useCallback(async () => {
    if (submitLock.current) return
    submitLock.current = true
    const requestGeneration = generation.current
    setSubmitting(true)
    setError(null)
    setJobStates({})
    setSubmittedResult(null)
    try {
      const result = await submitMultiAngle(coin, undefined, locale, controller.current.signal)
      if (requestGeneration !== generation.current) return
      setSubmittedResult(result)
      const deadline = Date.now() + 10 * 60 * 1000
      let transientFailures = 0
      const poll = async () => {
        if (requestGeneration !== generation.current) return
        const states = await Promise.all(
          Object.values(result.job_ids).map((jobId) => getAnalysisJob(jobId, controller.current.signal)),
        )
        if (requestGeneration !== generation.current) return
        const nextStates: Record<string, { state: string; error?: string }> = {}
        const entries = Object.entries(result.job_ids)
        states.forEach((state, idx) => {
          if (state.ok) nextStates[entries[idx][0]] = { state: state.data.state }
          else nextStates[entries[idx][0]] = { state: 'error', error: 'unreachable' }
        })
        setJobStates({ ...nextStates })
        if (states.some((state) => !state.ok)) {
          transientFailures += 1
          if (transientFailures > 5) throw new Error(t('maErrorStatusRead'))
          schedule(() => { void poll().catch(handlePollError) }, 1500)
          return
        }
        transientFailures = 0
        const failed = states.find((state) => state.ok && state.data.state === 'failed')
        if (failed?.ok) {
          throw new Error(failed.data.error || t('maErrorJobFailed'))
        }
        if (states.every((state) => state.ok && state.data.state === 'completed')) {
          const data = await fetchMultiAngleReport(coin, result.snapshot_id, controller.current.signal)
          if (requestGeneration !== generation.current) return
          if (data.multi_angle) {
            setReport(normalizeMultiAngleReport(data.multi_angle))
            setSubmitting(false)
            setSubmittedResult(null)
            submitLock.current = false
            return
          }
        }
        if (Date.now() >= deadline) {
          throw new Error(t('maErrorTimeout'))
        }
        schedule(() => { void poll().catch(handlePollError) }, 1500)
      }
      const handlePollError = (reason: unknown) => {
        if (requestGeneration !== generation.current) return
        setError(reason instanceof Error ? reason.message : t('maErrorStatusRead'))
        setSubmitting(false)
        setSubmittedResult(null)
        submitLock.current = false
      }
      schedule(() => { void poll().catch(handlePollError) }, 1000)
    } catch (reason) {
      if (requestGeneration !== generation.current) return
      setError(reason instanceof Error ? reason.message : t('maErrorSubmit'))
      setSubmitting(false)
      setSubmittedResult(null)
      submitLock.current = false
    }
  }, [coin, locale, schedule, t])

  const handleAngleClick = useCallback(async (angle: AngleResult) => {
    onAngleClick?.(angle)
    if (!angle.job_id) return
    if (expanded?.jobId === angle.job_id) {
      setExpanded(null)
      return
    }
    const requestGeneration = generation.current
    const result = await getAnalysisJob(angle.job_id, controller.current.signal)
    if (requestGeneration !== generation.current) return
    if (!result.ok || result.data.state !== 'completed' || !result.data.result) {
      setError(t('maErrorDetailNotReady'))
      return
    }
    setExpanded({ jobId: angle.job_id, data: result.data.result })
  }, [expanded?.jobId, onAngleClick, t])

  if (loading) {
    return <div className="animate-pulse text-center py-8 text-gray-400" role="status">{t('maTitle')}...</div>
  }

  const submitControls = (
    <div className={report ? 'mt-4 border-t border-gray-700 pt-4' : ''}>
      <button
        onClick={handleSubmit}
        disabled={submitting}
        className="px-4 py-2 rounded-lg font-medium transition-colors"
        style={{ backgroundColor: submitting ? '#374151' : '#7c3aed', color: '#fff' }}
        aria-label={t('maSubmit')}
        aria-describedby={costHintId}
      >
        {submitting ? t('maSubmitting') : `⚡ ${t('maSubmit')}`}
      </button>
      <p id={costHintId} className="text-xs text-gray-500 mt-2">{t('maCostWarning')}</p>
      {submitting && submittedResult && (
        <div className="mt-4 space-y-2" role="status" aria-live="polite">
          <p className="text-sm text-gray-400">
            {t('maProgressTemplate', {
              n: String(Object.values(jobStates).filter((s) => s.state === 'completed').length),
              total: String(Object.keys(submittedResult.job_ids).length),
            })}
          </p>
          {Object.entries(submittedResult.job_ids).map(([angle]) => {
            const state = jobStates[angle]?.state ?? 'queued'
            const color = state === 'completed' ? '#22c55e' : state === 'failed' ? '#ef4444' : '#eab308'
            return (
              <div key={angle} className="flex items-center gap-2 text-sm">
                <span className="w-2 h-2 rounded-full" style={{ backgroundColor: color }} />
                <span>{modeLabels[angle] ?? angle}</span>
                <span className="text-gray-400">
                  {state === 'error' ? t('maErrorStatusRead') : jobStateLabel(state, t)}
                </span>
              </div>
            )
          })}
        </div>
      )}
      {error && <p className="text-red-400 mt-2 text-sm" role="alert">{error}</p>}
    </div>
  )

  if (!report) {
    return (
      <div className="text-center py-8">
        {!submitting && !error && (emptyState === undefined
          ? <p className="text-gray-400 mb-4">{t('maNoResult')}</p>
          : emptyState)}
        {submitControls}
      </div>
    )
  }

  const normalizedReport = normalizeMultiAngleReport(report)
  const directionDivergences = normalizedReport.direction_divergences ?? []
  const completenessGaps = normalizedReport.completeness_gaps ?? []
  const evidenceOverlaps = normalizedReport.evidence_overlaps ?? []
  const displayConflicts = normalizedReport.conflicts.filter(
    (conflict) => conflict.conflict_type === 'direction_divergence' || conflict.conflict_type === 'confidence_gap',
  )
  const consensusKey = CONSENSUS_KEY_MAP[normalizedReport.consensus]
  const consensusLabel = consensusKey ? t(consensusKey as MessageKey) : normalizedReport.consensus

  return (
    <section aria-label={t('maTitle')} className="rounded-xl border border-gray-700 p-4">
      {(submitting || error) && <p className="mb-3 text-sm text-gray-400">{t('previousAnalysisResult')}</p>}
      {/* Header */}
      <div className="flex flex-wrap items-baseline justify-between gap-2 mb-4">
        <h3 className="text-lg font-bold">{coin} {t('maTitle')}</h3>
        <span className="text-xs text-gray-400 font-mono">snapshot: {report.snapshot_id.slice(0, 20)}...</span>
      </div>

      {/* Consensus bar */}
      <div className="flex flex-wrap items-center gap-4 mb-4 p-3 rounded-lg" style={{ backgroundColor: 'rgba(124, 58, 237, 0.1)' }}>
        <span className="text-base font-semibold">{consensusLabel}</span>
        {report.decision_state !== 'normal' && (
          <span className="text-sm text-orange-400">
            {report.decision_state === 'partial_abstain' ? t('maPartialAbstain') : t('maFullAbstain')}
          </span>
        )}
        <span className="text-sm text-gray-300">
          {t('maConfidence')} {report.consensus_confidence.toFixed(2)}
        </span>
        <span className="text-sm text-gray-300">
          {t('maIndependence')} {(report.evidence_independence * 100).toFixed(0)}%
        </span>
        {directionDivergences.length > 0 && (
          <span className="text-sm text-orange-400">
            {directionDivergences.length} {t('maConflict')}
          </span>
        )}
      </div>

      {/* Angle table (desktop) / cards (mobile) */}
      <div className="hidden md:block overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-gray-400 border-b border-gray-700">
              <th className="py-2 px-2">{t('maAngle')}</th>
              <th className="py-2 px-2">{t('maDirection')}</th>
              <th className="py-2 px-2">{t('maConfidence')}</th>
              <th className="py-2 px-2">{t('maState')}</th>
              <th className="py-2 px-2">{t('maConflict')}</th>
            </tr>
          </thead>
          <tbody>
            {report.angles.map((angle) => (
              <tr
                key={angle.angle}
                className="border-b border-gray-800 hover:bg-gray-800/50 cursor-pointer transition-colors"
                onClick={() => { void handleAngleClick(angle) }}
                role="button"
                tabIndex={0}
                aria-label={t('maAngleDetailLabel', { angle: modeLabels[angle.angle] ?? angle.angle })}
                onKeyDown={(e) => (e.key === 'Enter' || e.key === ' ') && void handleAngleClick(angle)}
              >
                <td className="py-2 px-2 font-medium">{modeLabels[angle.angle] ?? angle.angle}</td>
                <td className="py-2 px-2">{angle.decision_state === 'abstain' ? '—' : angle.direction}</td>
                <td className="py-2 px-2">
                  {angle.decision_state === 'abstain' ? '—' : angle.calibrated_confidence.toFixed(2)}
                </td>
                <td className="py-2 px-2">
                  <span
                    className="inline-block w-2 h-2 rounded-full mr-1"
                    style={{ backgroundColor: STATE_COLORS[angle.decision_state] ?? '#6b7280' }}
                  />
                  {(() => { const dsKey = DECISION_STATE_KEY[angle.decision_state]; return dsKey ? t(dsKey as MessageKey) : angle.decision_state })()}
                </td>
                <td className="py-2 px-2">
                  <ConflictBadge conflicts={displayConflicts} currentAngle={angle.angle} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Mobile cards */}
      <div className="md:hidden grid gap-3">
        {report.angles.map((angle) => (
          <div
            key={angle.angle}
            className="rounded-lg border border-gray-700 p-3 cursor-pointer hover:border-purple-500 transition-colors"
            onClick={() => { void handleAngleClick(angle) }}
            role="button"
            tabIndex={0}
            aria-label={t('maAngleDetailLabel', { angle: modeLabels[angle.angle] ?? angle.angle })}
            onKeyDown={(e) => (e.key === 'Enter' || e.key === ' ') && void handleAngleClick(angle)}
          >
            <div className="flex items-center justify-between mb-1">
              <span className="font-medium">{modeLabels[angle.angle] ?? angle.angle}</span>
              <span
                className="text-xs px-2 py-0.5 rounded-full"
                style={{ backgroundColor: STATE_COLORS[angle.decision_state] ?? '#6b7280', color: '#fff' }}
              >
                {angle.decision_state === 'abstain' ? t('maDecisionAbstain') : angle.direction}
              </span>
            </div>
            {angle.decision_state !== 'abstain' && (
              <div className="text-xs text-gray-400">
                {t('maInfoCompleteness')} {angle.calibrated_confidence.toFixed(2)}
              </div>
            )}
            <ConflictBadge conflicts={displayConflicts} currentAngle={angle.angle} />
          </div>
        ))}
      </div>

      {/* Independent synthesis dimensions: do not collapse source overlap into divergence. */}
      <div className="mt-4 grid gap-3 md:grid-cols-3 text-sm">
        <div className="rounded-lg border border-orange-900/60 p-3">
          <strong>{t('maDirectionDivergences')}</strong>
          <p className="text-gray-400">{t('maDirectionDivergenceCount', { count: directionDivergences.length })}</p>
        </div>
        <div className="rounded-lg border border-yellow-900/60 p-3">
          <strong>{t('maCompletenessGaps')}</strong>
          <p className="text-gray-400">{t('maCompletenessGapCount', { count: completenessGaps.length })}</p>
        </div>
        <div className="rounded-lg border border-blue-900/60 p-3">
          <strong>{t('maEvidenceOverlaps')}</strong>
          <p className="text-gray-400">{t('maEvidenceOverlapCount', { count: evidenceOverlaps.length })}</p>
        </div>
      </div>
      {report.evidence_independence === 0 && (
        <p className="mt-3 text-sm text-orange-300">{t('maNoIndependentCorroboration')}</p>
      )}

      {/* Limits */}
      {report.limits.length > 0 && (
        <div className="mt-4 text-xs text-gray-400">
          {report.limits.map((lim, i) => (
            <p key={i} className="mb-1">⚠️ {lim}</p>
          ))}
        </div>
      )}

      {/* Synthesis summary */}
      <div className="mt-3 text-sm text-gray-300 italic">
        {report.narration ?? report.synthesis_summary}
      </div>
      {expanded && (
        <div className="mt-4 border-t border-gray-700 pt-4">
          <AnalysisReportView data={expanded.data} />
        </div>
      )}
      {submitControls}
    </section>
  )
}
