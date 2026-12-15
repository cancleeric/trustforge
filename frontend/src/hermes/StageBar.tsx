import { useEffect, useRef } from 'react'
import { HERMES_CYAN, HERMES_AMBER, HERMES_RED, STAGE_DEFS, type GalaxyCoin, type SelectedDerivation } from '../lib/hermesData'
import { modeLabel, useHermesI18n } from './hermesI18n'
import type { HermesWorkspaceModule } from './HermesModuleDeck'
import type { BridgeHologramData } from '../components/BridgeHologramContext'
import type { AnalysisFlowData } from '../lib/endpoints'
import { moduleStageLabels } from './stagePresentation'
import { workspaceStageId } from './workspaceStageDetails'

interface StageBarProps {
  selCoin: GalaxyCoin
  derivation: SelectedDerivation
  selectedStage: string | null
  onSelectStage: (id: string) => void
  mode?: HermesWorkspaceModule | null
  telemetry?: BridgeHologramData | null
  activity?: { status: 'ready' | 'loading'; coin: string; mode: string; question: string }
  flow?: AnalysisFlowData | null
  expanded?: boolean
  onToggle?: () => void
}

// A retained report owns its context, including legacy reports with no run ID.
function pipelineState(telemetry: BridgeHologramData | null, flow: AnalysisFlowData | null, loading: boolean) {
  const report = telemetry?.analysis?.report
  const runId = report ? telemetry?.analysis?.execution?.run_id ?? telemetry?.runId : telemetry?.runId
  const live = !report && !runId ? flow?.stages : undefined
  if (telemetry?.pipelineStages?.some(stage => stage.status === 'failed') || live?.some(stage => stage.current?.error)) return 'failed'
  if (loading || telemetry?.pipelineStages?.some(stage => stage.status === 'pending') || live?.some(stage => stage.current || stage.queued > 0)) return 'running'
  if (report || telemetry?.pipelineStages?.some(stage => stage.status === 'completed')) return 'completed'
  return runId ? 'snapshot' : 'idle'
}

export default function StageBar({ selCoin, selectedStage, onSelectStage, mode = null, telemetry = null, activity, flow, expanded = true, onToggle }: StageBarProps) {
  const { locale, t } = useHermesI18n()
  const stageTrigger = useRef<HTMLButtonElement | null>(null)
  useEffect(() => {
    if (selectedStage === null && stageTrigger.current) {
      stageTrigger.current.focus()
      stageTrigger.current = null
    }
  }, [selectedStage])
  const state = pipelineState(telemetry, flow ?? null, activity?.status === 'loading')
  const moduleLabels = moduleStageLabels(locale)
  const analysis = telemetry?.analysis?.report.coin.toLowerCase() === selCoin.id ? telemetry.analysis : undefined
  const report = analysis?.report
  const runId = report ? analysis?.execution?.run_id ?? telemetry?.runId : mode ? telemetry?.runId : undefined
  const evidence = Array.isArray(analysis?.evidence) ? analysis.evidence : null
  const flagsKnown = evidence !== null && evidence.every(item => Array.isArray(item.flags))
  const score = report?.confidence
  const reportMetrics: Record<string, { metric: string | null; unit: string }> = {
    scan: { metric: evidence === null ? null : String(evidence.length), unit: locale === 'zh-TW' ? '報告證據' : 'report evidence' },
    filter: { metric: flagsKnown ? String(evidence!.filter(item => item.flags.length === 0).length) : null, unit: locale === 'zh-TW' ? '無旗標證據' : 'unflagged evidence' },
    crossverify: { metric: report?.cross_source_signal ? report.cross_source_signal.type === 'divergence' ? t('divergence') : locale === 'zh-TW' ? '共識' : 'Consensus' : null, unit: locale === 'zh-TW' ? '報告訊號' : 'report signal' },
    manipulation: { metric: flagsKnown ? String(evidence!.filter(item => item.flags.length > 0).length) : null, unit: locale === 'zh-TW' ? '有旗標證據' : 'flagged evidence' },
    composite: { metric: typeof score === 'number' && Number.isFinite(score) ? String(Math.round(score <= 1 ? score * 100 : score)) : null, unit: '/ 100' },
  }
  const liveFlow = !report && !runId && flow?.stages.some((stage) => stage.current || stage.queued > 0)
  const engineStages = mode === 'analyze' && liveFlow ? flow?.stages.map((stage) => ({
    id: stage.id,
    label: moduleLabels.analyze[flow.stages.indexOf(stage)],
    metric: String(stage.current ? 1 : 0),
    unit: stage.next_retry_at
      ? `${t('queued')} ${stage.queued} · ${Math.max(0, Math.ceil(stage.next_retry_at - Date.now() / 1000))}s ${t('retryIn')}`
      : `${stage.current ? t('processing') : t('standby')} · ${t('queued')} ${stage.queued} · ${t('retryLabel')} ${stage.current?.retry_count ?? 0}`,
    status: stage.current?.error ? 'failed' as const : 'pending' as const,
  })) : mode === 'analyze' ? telemetry?.pipelineStages : undefined
  const currentWork = report || runId ? undefined : flow?.stages.find((stage) => stage.current)?.current
  const stages = STAGE_DEFS.map((stage, index) => {
    const metric = reportMetrics[stage.id]
    const engine = engineStages?.[index]
    const unavailable = metric?.metric === null
    return {
      ...stage,
      color: engine ? engine.status === 'failed' ? HERMES_RED : engine.status === 'completed' ? HERMES_CYAN : HERMES_AMBER : mode || unavailable ? HERMES_AMBER : HERMES_CYAN,
      metric: engine?.metric ?? (mode || unavailable ? '--' : metric?.metric ?? '--'),
      unit: engine?.unit ?? (mode ? (locale === 'zh-TW' ? '等待執行' : 'PENDING') : unavailable ? (locale === 'zh-TW' ? '未取得' : 'Unavailable') : metric?.unit ?? ''),
      label: engine?.label ?? (mode ? moduleLabels[mode][index] : stage.id === 'scan' ? t('scan') : stage.id === 'filter' ? t('filter') : stage.id === 'crossverify' ? t('crossverify') : stage.id === 'manipulation' ? t('manipulation') : t('composite')),
    }
  })

  return (
    <section data-pipeline-state={state} className={`hermes-energy-deck${expanded ? ' is-expanded' : ' is-collapsed'}`} aria-label={locale === 'zh-TW' ? 'Hermes 能量管線' : 'Hermes energy pipeline'}>
      {onToggle && <button type="button" className="hermes-pipeline-toggle" aria-expanded={expanded} aria-controls="hermes-pipeline-nodes" onClick={onToggle}>
        {locale === 'zh-TW' ? '空閒管線' : 'Idle pipeline'} · {expanded ? (locale === 'zh-TW' ? '收合節點' : 'Hide stages') : (locale === 'zh-TW' ? '查看節點' : 'Show stages')}
      </button>}
      <div className="hermes-engine-activity" role="status" aria-live="polite">
        <i className={`is-${state}`} />
        <b>{state === 'failed' ? (locale === 'zh-TW' ? '執行異常' : 'Execution error') : state === 'running' ? t('analyzingLabel') : report ? t('homeReportTitle') : runId ? t('snapshotLockedLabel') : (locale === 'zh-TW' ? '尚無執行結果' : 'No execution result')}</b>
        {currentWork?.error && <small className="hermes-pipeline-error">{currentWork.error}</small>}
        <span>{currentWork?.coin ?? activity?.coin ?? selCoin.name}</span>
        <span>{modeLabel(currentWork?.mode ?? telemetry?.analysisMode ?? activity?.mode ?? mode ?? 'multi_source', t)}</span>
        <strong title={currentWork?.question ?? report?.question ?? telemetry?.question ?? activity?.question}>{currentWork?.question ?? report?.question ?? telemetry?.question ?? activity?.question ?? '等待有效題目'}</strong>
        {currentWork?.snapshot_id && <small>snapshot {currentWork.snapshot_id}</small>}
        {(report?.generated_at ?? telemetry?.snapshotAt) && <small>snapshot {report?.generated_at ?? telemetry?.snapshotAt}</small>}
        {(report || runId) && <small>run {runId || t('homeReportTimeUnknown')}</small>}
      </div>
      {expanded && <>
      <div className="hermes-energy-conduit" aria-hidden="true">
        <i className="hermes-energy-packet packet-a" />
        <i className="hermes-energy-packet packet-b" />
        <i className="hermes-energy-packet packet-c" />
      </div>
      <div id="hermes-pipeline-nodes" className="hermes-energy-nodes">
        {stages.map((stage, index) => {
          const stageSelectionId = mode ? workspaceStageId(mode, index) : stage.id
          const selected = selectedStage === stageSelectionId
          return (
            <span key={stage.id} className="hermes-stage-with-arrow">
              {index > 0 && <span className="hermes-stage-arrow" aria-hidden="true">→</span>}
              <button
                type="button"
                aria-pressed={selected}
                aria-label={stage.label}
                onClick={event => { stageTrigger.current = event.currentTarget; onSelectStage(stageSelectionId) }}
                className={`hermes-energy-station${selected ? ' is-selected' : ''}`}
                style={{ '--station-color': stage.color } as React.CSSProperties}
              >
                <span className="hermes-energy-index">0{index + 1}</span>
                <i className="hermes-energy-junction"><b /></i>
                <span className="hermes-energy-copy">
                  <strong>{stage.label}</strong>
                  {/* N80：狀態串（「0 待命 · 排隊 5 · 重試 0」）在窄欄位會被截，
                      CSS 已放寬成兩列，這裡再補 title 當最後保險——兩列還放不下時
                      滑鼠停留仍能看到全文。 */}
                  <small title={`${stage.metric} ${stage.unit}`.trim()}><b>{stage.metric}</b> {stage.unit}</small>
                </span>
              </button>
            </span>
          )
        })}
      </div>
      <div className="hermes-engine" aria-label="Hermes Engine">
        <span className="hermes-engine-rings"><i /><b /></span>
        <span><strong>HERMES</strong><small>{flow ? (state === 'running' ? t('engineRunningLabel') : t('engineStandbyLabel')) : t('engineStatusUnavailable')}</small></span>
      </div>
      </>}
    </section>
  )
}
