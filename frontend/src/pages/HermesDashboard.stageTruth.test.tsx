// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { useEffect } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { BridgeHologramData } from '../components/BridgeHologramContext'
import type { AnalyzeData } from '../lib/types'
import { getOverview, getAnalysisFlow } from '../lib/endpoints'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import HermesDashboard from './HermesDashboard'

const fixture = vi.hoisted(() => ({ telemetry: null as BridgeHologramData | null }))
vi.mock('../lib/endpoints', () => ({
  getOverview: vi.fn().mockResolvedValue({ ok: false, error: { message: 'offline' } }),
  getCosts: vi.fn().mockResolvedValue({ ok: true, data: { total_cost_usd: 0 } }),
  getHealth: vi.fn().mockResolvedValue({ ok: true, data: { version: 'test' } }),
  getAnalysisFlow: vi.fn().mockResolvedValue({ ok: true, data: { stages: [] } }),
  getAnalysisJourney: vi.fn().mockResolvedValue({ ok: true, data: { jobs: [], dead_letters: [] } }),
  getAnalysisQuestionContext: vi.fn().mockResolvedValue({ ok: true, data: { matches: [], conversation: [] } }),
  getHermesUpgrades: vi.fn().mockResolvedValue({ ok: false }),
  getWhaleSummary: vi.fn().mockResolvedValue({ ok: true, data: null }),
}))
vi.mock('../hermes/HermesTopBar', () => ({ default: () => null }))
vi.mock('../hermes/HermesHeroTagline', () => ({ default: () => null }))
vi.mock('../hermes/CurrencyGalaxy', () => ({ default: () => null }))
vi.mock('../hermes/HermesLeftRail', () => ({ default: ({ onHome }: { onHome: () => void }) => <button onClick={onHome}>Return home</button> }))
vi.mock('../hermes/HermesRightRail', () => ({ default: () => null }))
vi.mock('../hermes/HermesModuleDeck', () => ({ default: function MockModuleDeck({ onTelemetry }: { onTelemetry: (data: BridgeHologramData | null) => void }) {
  useEffect(() => { onTelemetry(fixture.telemetry); return () => onTelemetry(null) }, [onTelemetry])
  return null
} }))
vi.mock('../components/AgentCoreStatusBadge', () => ({ default: () => null }))
vi.mock('../hermes/FpsMeter', () => ({ default: () => null }))
vi.mock('../lib/useReducedMotion', () => ({ useReducedMotion: () => ({ reducedMotion: true, toggle: () => {} }) }))
vi.mock('../hermes/useAdaptiveQuality', () => ({ useAdaptiveQuality: () => ({ fps: 60, quality: 'high', measuring: false }) }))

// StageBar, StageDrilldown and WorkspaceStageDrilldown are intentionally real.
function realReport(): BridgeHologramData {
  const data = {
    version: 'test',
    report: { coin: 'BTC', question: 'Original zero report', question_type: 'multi_source',
      market_judgment: 'Only real conclusion', generated_at: '2026-12-14T01:00:00Z',
      confidence: 0, calibrated_confidence: 0.81, decision_state: 'abstain',
      cross_source_signal: null, facts: ['Only real fact'], inferences: [], key_basis: [],
      limits: ['Only real limit'], could_flip: [], contrarian: [], direction: 'unknown' },
    evidence: [], trust_components_aggregate: { reputation: 0, corroboration: null, recency: 0.4, manipulation: null },
    trust_radar: {}, price_provenance: {}, execution_log: [],
    execution: { agent: 'hermes', run_id: 'run-zero', nodes: [], started_at: '2026-12-14T01:00:00Z', elapsed_sec: 1, budget_sec: 1 },
  } as AnalyzeData
  return { analysis: data, trustScore: 0, primaryLabel: 'BTC', question: data.report.question,
    snapshotAt: data.report.generated_at, runId: 'run-zero', componentScores: { reputation: 0, corroboration: null, recency: 0.4, resistance: null } }
}
function footer() { return screen.getByRole('region', { name: /Hermes (能量管線|energy pipeline)/ }) }
function expandIdle() {
  const toggle = within(footer()).queryByRole('button', { expanded: false })
  if (toggle) fireEvent.click(toggle)
}
function metric(name: string) { expandIdle(); return within(footer()).getByRole('button', { name }).querySelector('small')! }
function mount(path = '/?qa=1&coin=BTC') { return render(<MemoryRouter initialEntries={[path]}><HermesI18nProvider><HermesDashboard /></HermesI18nProvider></MemoryRouter>) }
async function settle() { await act(async () => { await Promise.resolve() }) }
async function returnWithReport(value = realReport()) {
  fixture.telemetry = value
  mount('/?qa=1&coin=BTC&workspace=analyze')
  await settle()
  fireEvent.click(screen.getByRole('button', { name: 'Return home' }))
  await settle()
}
beforeEach(() => {
  vi.useFakeTimers()
  fixture.telemetry = null
  document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
  document.cookie = 'diandian_onboarding_done=1; path=/'
  vi.mocked(getOverview).mockResolvedValue({ ok: false, error: { code: 'offline', message: 'offline' } })
  vi.mocked(getAnalysisFlow).mockResolvedValue({ ok: true, data: { stages: [] } } as never)
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({ ok: false }) })))
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('WP04 actual parent/footer/drilldown report provenance', () => {
  it.each(['no overview', 'overview only'])('%s: every footer metric is unknown without a report', async kind => {
    if (kind === 'overview only') vi.mocked(getOverview).mockResolvedValue({ ok: true, data: { coins: [{ coin: 'BTC', trust_score: 0.59, generated_at: '2026-12-14' }] } } as never)
    mount()
    await settle()
    for (const label of ['來源掃描', '可信過濾', '交叉驗證', '操縱偵測', '綜合信任分數']) expect(metric(label)).toHaveTextContent('-- 未取得')
    expect(footer()).not.toHaveTextContent('35%')
    expect(metric('綜合信任分數')).not.toHaveTextContent('59')
  })
  it.each(['來源掃描', '可信過濾', '交叉驗證', '操縱偵測', '綜合信任分數'])('%s: parent click cannot expose template sources, scores, or reasoning', async label => {
    mount()
    await settle()
    expandIdle()
    fireEvent.click(within(footer()).getByRole('button', { name: label }))
    const drawer = screen.getByRole('dialog')
    expect(within(drawer).getByRole('status')).toHaveTextContent('尚無已查看的真實報告')
    expect(drawer).not.toHaveTextContent(/Macro Research Desk|Regulatory Filings Monitor|Social Sentiment Scanner|Composite signal reflects|Confidence is directionally|Elevated social-sentiment|61|57|63|51|35%/)
  })
  it('uses a matching real report zero and retained evidence scope, not overview or calibrated confidence', async () => {
    await returnWithReport()
    expect(metric('來源掃描')).toHaveTextContent('0 報告證據')
    expect(metric('可信過濾')).toHaveTextContent('0 無旗標證據')
    expect(metric('操縱偵測')).toHaveTextContent('0 有旗標證據')
    expect(metric('綜合信任分數')).toHaveTextContent('0 / 100')
    expect(metric('交叉驗證')).toHaveTextContent('-- 未取得')
    expect(footer()).toHaveTextContent('run-zero')
    expect(footer()).toHaveTextContent('Original zero report')
    fireEvent.click(within(footer()).getByRole('button', { name: '綜合信任分數' }))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('run-zero')
    expect(drawer).toHaveTextContent('Only real fact')
    expect(drawer).toHaveTextContent('Only real conclusion')
    expect(within(drawer).getByText('來源信譽').parentElement!.lastElementChild).toHaveTextContent(/^0$/)
    expect(within(drawer).getByText('交叉佐證').parentElement!.lastElementChild).toHaveTextContent('未提供')
    expect(drawer).not.toHaveTextContent('Macro Research Desk')
  })
  it('keeps missing evidence/flags and a missing cross signal unknown even when a report exists', async () => {
    const value = realReport()
    delete (value.analysis as Partial<AnalyzeData>).evidence
    await returnWithReport(value)
    for (const label of ['來源掃描', '可信過濾', '操縱偵測', '交叉驗證']) expect(metric(label)).toHaveTextContent('-- 未取得')
    fireEvent.click(within(footer()).getByRole('button', { name: '操縱偵測' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('未提供')
    expect(screen.getByRole('dialog')).not.toHaveTextContent(/Social Sentiment Scanner|本次無確定操縱旗標/)
  })
  it('does not treat missing per-evidence flags as a measured zero', async () => {
    const value = realReport()
    value.analysis!.evidence = [{ source: 'actual-source', flags: undefined }] as unknown as AnalyzeData['evidence']
    await returnWithReport(value)
    expect(metric('可信過濾')).toHaveTextContent('-- 未取得')
    expect(metric('操縱偵測')).toHaveTextContent('-- 未取得')
    fireEvent.click(within(footer()).getByRole('button', { name: '操縱偵測' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('未提供')
  })
  it('rejects a report from another coin through the actual parent telemetry path', async () => {
    const other = realReport()
    other.analysis!.report.coin = 'ETH'
    await returnWithReport(other)
    expect(metric('綜合信任分數')).toHaveTextContent('-- 未取得')
    fireEvent.click(within(footer()).getByRole('button', { name: '綜合信任分數' }))
    expect(screen.getByRole('dialog')).not.toHaveTextContent('Only real conclusion')
    expect(screen.getByRole('dialog')).toHaveTextContent('尚無已查看的真實報告')
  })
  it('preserves actual live worker activity while the report remains unavailable', async () => {
    vi.mocked(getAnalysisFlow).mockResolvedValue({ ok: true, data: { stages: [{ id: 'ingest', queued: 2, current: { coin: 'BTC', mode: 'risk', question: 'Actual live task', snapshot_id: 'actual-snapshot', started_at: 1, retry_count: 1, error: null } }] } } as never)
    mount('/?qa=1&coin=BTC&workspace=analyze')
    await settle()
    expect(metric('來源蒐集')).toHaveTextContent('1 處理中')
    expect(metric('來源蒐集')).toHaveTextContent('2')
    expect(footer()).toHaveTextContent('Actual live task')
    expect(footer()).toHaveTextContent('actual-snapshot')
  })
  it('retains active analysis pipeline telemetry and non-analysis workspace unknown contracts', async () => {
    fixture.telemetry = { ...realReport(), pipelineStages: [{ id: 'ingest', label: 'Actual stage', metric: '0', unit: 'actual work items', status: 'completed' }] }
    const view = mount('/?qa=1&coin=BTC&workspace=analyze')
    await settle()
    expect(metric('Actual stage')).toHaveTextContent('0 actual work items')
    view.unmount()
    fixture.telemetry = null
    mount('/?qa=1&coin=BTC&workspace=compare')
    await settle()
    expect(metric('市場 A')).toHaveTextContent('-- 等待執行')
    fireEvent.click(within(footer()).getByRole('button', { name: '市場 A' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('尚無可驗證階段資料')
  })
})

function globalFlow(coin: string) {
  return { ok: true, data: { stages: ['ingest', 'claims', 'trust', 'bind', 'deliver'].map(id => ({
    id, queued: 0, current: { coin, mode: 'risk', question: 'OTHER_RUN_GLOBAL_TASK', snapshot_id: 'OTHER_RUN_GLOBAL_SNAPSHOT', started_at: 1, retry_count: 0, error: null },
  })) } } as Awaited<ReturnType<typeof getAnalysisFlow>>
}

describe('WP04 identity/copy boundaries', () => {
  it.each([
    ['ETH', '來源掃描'], ['ETH', '綜合信任分數'], ['BTC', '來源掃描'], ['BTC', '綜合信任分數'],
  ])('legacy report excludes global %s worker from retained report footer and %s drawer', async (coin, label) => {
    const value = realReport()
    delete value.analysis!.execution
    delete value.runId
    vi.mocked(getAnalysisFlow).mockResolvedValue(globalFlow(coin))
    await returnWithReport(value)
    expect.soft(footer()).toHaveTextContent('Original zero report')
    expect.soft(footer()).toHaveTextContent('run 未提供')
    expect.soft(footer()).not.toHaveTextContent('OTHER_RUN_GLOBAL_TASK')
    expect.soft(footer()).not.toHaveTextContent('OTHER_RUN_GLOBAL_SNAPSHOT')
    fireEvent.click(within(footer()).getByRole('button', { name: label }))
    const drawer = screen.getByRole('dialog')
    expect(drawer).toHaveTextContent('run 未提供')
    expect(drawer).not.toHaveTextContent(/OTHER_RUN_GLOBAL_TASK|OTHER_RUN_GLOBAL_SNAPSHOT|HERMES WORKER/)
  })
  it('retains an identified report without mixing global workers', async () => {
    vi.mocked(getAnalysisFlow).mockResolvedValue(globalFlow('ETH'))
    await returnWithReport()
    expect(footer()).toHaveTextContent('Original zero report')
    expect(footer()).toHaveTextContent('run-zero')
    expect(footer()).not.toHaveTextContent('OTHER_RUN_GLOBAL_TASK')
    fireEvent.click(within(footer()).getByRole('button', { name: '來源掃描' }))
    expect(screen.getByRole('dialog')).not.toHaveTextContent('OTHER_RUN_GLOBAL_TASK')
  })
  it('keeps legitimate global worker context when no report is selected', async () => {
    vi.mocked(getAnalysisFlow).mockResolvedValue(globalFlow('ETH'))
    mount()
    await settle()
    expect(footer()).toHaveTextContent('OTHER_RUN_GLOBAL_TASK')
    expect(metric('來源掃描')).toHaveTextContent('-- 未取得')
    fireEvent.click(within(footer()).getByRole('button', { name: '來源掃描' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('OTHER_RUN_GLOBAL_TASK')
    expect(screen.getByRole('dialog')).toHaveTextContent('尚無已查看的真實報告')
  })
  it.each([
    ['zh-TW', 'scan'], ['en', 'scan'], ['zh-TW', 'filter'], ['en', 'filter'],
  ])('%s %s education matches retained-evidence and flag semantics', async (locale, stage) => {
    document.cookie = `trustforge_hermes_locale=${locale}; path=/`
    await returnWithReport()
    const label = stage === 'scan' ? locale === 'en' ? 'Source Scan' : '來源掃描' : locale === 'en' ? 'Filter' : '可信過濾'
    fireEvent.click(within(footer()).getByRole('button', { name: label }))
    const drawer = screen.getByRole('dialog')
    expect(within(drawer).getByText(locale === 'en' ? 'WHAT THIS STAGE DOES' : '這一關在做什麼')).toBeInTheDocument()
    if (stage === 'scan') {
      expect(drawer).toHaveTextContent(locale === 'en' ? 'evidence retained in this report' : '報告保留的證據')
      expect(drawer).toHaveTextContent(locale === 'en' ? 'original collection total is not provided' : '原始蒐集總數未提供')
      expect(drawer).not.toHaveTextContent(/數量少通常代表|這一輪撈到幾則|low count usually means little recent public information/)
      expect(metric(label)).toHaveTextContent(locale === 'en' ? '0 report evidence' : '0 報告證據')
    } else {
      expect(drawer).toHaveTextContent(locale === 'en' ? 'grouped by manipulation flags' : '依操縱旗標分組')
      expect(drawer).toHaveTextContent(locale === 'en' ? 'not a source-quality pass rate' : '不代表來源品質通過率')
      expect(drawer).not.toHaveTextContent(/通過率低不是壞事|A low pass rate is fine/)
      expect(metric(label)).toHaveTextContent(locale === 'en' ? '0 unflagged evidence' : '0 無旗標證據')
    }
  })
})

describe('WP05 parent pipeline hierarchy', () => {
  it('starts idle collapsed, unmounts hidden nodes, reclaims reserved height and preserves toggle focus', async () => {
    const view = mount()
    await settle()
    const toggle = within(footer()).getByRole('button', { expanded: false })
    expect(within(footer()).getAllByRole('button')).toHaveLength(1)
    expect(footer()).toHaveAttribute('data-pipeline-state', 'idle')
    expect(view.container.querySelector('.hermes-dashboard')).toHaveClass('is-pipeline-collapsed')
    toggle.focus()
    fireEvent.click(toggle)
    expect(toggle).toHaveFocus()
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(view.container.querySelector('.hermes-dashboard')).toHaveClass('is-pipeline-expanded')
    fireEvent.click(within(footer()).getByRole('button', { name: '來源掃描' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('尚無已查看的真實報告')
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(within(footer()).getByRole('button', { name: '來源掃描' })).toHaveFocus()
    fireEvent.click(toggle)
    expect(within(footer()).queryByRole('button', { name: '來源掃描' })).toBeNull()
    expect(view.container.querySelector('.hermes-dashboard')).toHaveClass('is-pipeline-collapsed')
    expect(footer()).not.toHaveTextContent(/run |snapshot /)
  })
  it('keeps actual failed pipeline nodes, run and snapshot reachable without marking ready as complete', async () => {
    fixture.telemetry = { runId: 'failed-run', snapshotAt: 'failed-snapshot', pipelineStages: [{ id: 'ingest', label: 'Failed ingest', metric: '0', unit: 'failed items', status: 'failed', facts: [{ label: 'error', value: 'Actual failure' }] }] }
    mount('/?qa=1&coin=BTC&workspace=analyze')
    await settle()
    expect(footer()).toHaveAttribute('data-pipeline-state', 'failed')
    expect(footer()).toHaveTextContent('執行異常')
    expect(footer()).toHaveTextContent('failed-run')
    expect(footer()).toHaveTextContent('failed-snapshot')
    fireEvent.click(within(footer()).getByRole('button', { name: 'Failed ingest' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('Actual failure')
    expect(screen.getByRole('dialog')).toHaveTextContent('failed-run')
  })
  it('keeps live errors visible and stage details reachable without a report', async () => {
    const result = globalFlow('BTC')
    if (result.ok) result.data.stages[0].current!.error = 'Actual live failure'
    vi.mocked(getAnalysisFlow).mockResolvedValue(result)
    mount()
    await settle()
    expect(footer()).toHaveAttribute('data-pipeline-state', 'failed')
    expect(footer()).toHaveTextContent('Actual live failure')
    fireEvent.click(within(footer()).getByRole('button', { name: '來源掃描' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('OTHER_RUN_GLOBAL_SNAPSHOT')
  })
})
