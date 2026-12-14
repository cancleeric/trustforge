// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BridgeHologramProvider } from '../components/BridgeHologramContext'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import AnalyzePage from './AnalyzePage'

const { fetchReport, submitAngles, getAnalyze } = vi.hoisted(() => ({
  fetchReport: vi.fn(),
  submitAngles: vi.fn(),
  getAnalyze: vi.fn(),
}))

vi.mock('../lib/multiAngleEndpoints', async (original) => ({
  ...await original<typeof import('../lib/multiAngleEndpoints')>(),
  fetchMultiAngleReport: fetchReport,
  submitMultiAngle: submitAngles,
}))
vi.mock('../lib/endpoints', () => ({
  getAnalyze,
  currentNarrativeLocale: () => 'zh-Hant',
  registerAnalysisQuestion: vi.fn(),
  getAnalysisJob: vi.fn(),
}))
vi.mock('../components/AnalysisReportView', () => ({
  default: () => <div aria-label="general report">General result</div>,
}))

function renderAnalyze(path = '/analyze?coin=BTC') {
  return render(
    <HermesI18nProvider>
      <MemoryRouter initialEntries={[path]}>
        <BridgeHologramProvider value={{ data: null, setData: vi.fn() }}>
          <AnalyzePage />
        </BridgeHologramProvider>
      </MemoryRouter>
    </HermesI18nProvider>,
  )
}

function expectNoEmptyCopy() {
  expect(screen.queryByText('尚無分析資料')).not.toBeInTheDocument()
  expect(screen.queryByText('尚無五角度綜合分析結果')).not.toBeInTheDocument()
}

describe('AnalyzePage shared result empty state (WP03)', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    sessionStorage.clear()
    document.cookie = 'trustforge_hermes_locale=; expires=Thu, 01 Jan 1970 00:00:00 UTC'
    fetchReport.mockResolvedValue({ multi_angle: null })
  })

  it('shows one shared empty state and preserves the five-angle entry and cost hint', async () => {
    renderAnalyze()
    expect(await screen.findByText('尚無分析資料')).toBeInTheDocument()
    expect(screen.queryByText('尚無五角度綜合分析結果')).not.toBeInTheDocument()
    expect(screen.getByText(/請在分析表單選擇幣種與題型/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '執行五角度綜合分析' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '執行五角度綜合分析' })).toHaveAccessibleDescription(/多項分析工作.*未提供本次執行的單次報價/)
    expect(submitAngles).not.toHaveBeenCalled()
    expect(getAnalyze).not.toHaveBeenCalled()
  })

  it('shows five-angle loading instead of either empty message', () => {
    fetchReport.mockReturnValue(new Promise(() => {}))
    renderAnalyze()
    expect(screen.getByRole('status')).toHaveTextContent('五角度綜合分析')
    expectNoEmptyCopy()
  })

  it('shows five-angle errors and keeps its entry without claiming there are no results', async () => {
    fetchReport.mockRejectedValue(new Error('snapshot unavailable'))
    renderAnalyze()
    expect(await screen.findByRole('alert')).toHaveTextContent('snapshot unavailable')
    expect(screen.getByRole('button', { name: '執行五角度綜合分析' })).toBeEnabled()
    expectNoEmptyCopy()
  })

  it.each(['normal', 'partial_abstain'])('shows a %s five-angle report without a general empty card', async (decisionState) => {
    fetchReport.mockResolvedValue({ multi_angle: {
      coin: 'BTC', snapshot_id: 'real-contract-fixture', consensus: '偏多',
      decision_state: decisionState, consensus_confidence: 0.7,
      evidence_independence: 1, conflicts: [], agreement_matrix: {},
      synthesis_summary: 'Fixture result', limits: [], generated_at: '2026-12-14',
      angles: [],
    } })
    renderAnalyze()
    expect(await screen.findByText('Fixture result')).toBeInTheDocument()
    if (decisionState === 'partial_abstain') expect(screen.getByText('部分角度棄權')).toBeInTheDocument()
    expectNoEmptyCopy()
  })

  it('replaces the shared empty state with submission/progress and does not double submit', async () => {
    submitAngles.mockResolvedValue({
      job_ids: { risk: 'fixture-job' }, snapshot_id: 'fixture-next', coin: 'BTC',
    })
    renderAnalyze()
    const button = await screen.findByRole('button', { name: '執行五角度綜合分析' })
    fireEvent.click(button)
    fireEvent.click(button)
    expectNoEmptyCopy()
    expect(await screen.findByText(/已完成 0\/1/)).toBeInTheDocument()
    expect(submitAngles).toHaveBeenCalledTimes(1)
    expect(button).toBeDisabled()
  })

  it('keeps a general analysis loading state without a second empty card', async () => {
    getAnalyze.mockReturnValue(new Promise(() => {}))
    renderAnalyze('/analyze?coin=BTC&sample=1')
    await waitFor(() => expect(fetchReport).toHaveBeenCalled())
    expectNoEmptyCopy()
    expect(await screen.findByRole('button', { name: '執行五角度綜合分析' })).toBeEnabled()
  })

  it('keeps a general error and its existing retry without empty copy', async () => {
    getAnalyze.mockResolvedValue({ ok: false, error: { code: 'fixture_unavailable', message: 'general timeout' } })
    renderAnalyze('/analyze?coin=BTC&sample=1')
    expect(await screen.findByRole('alert')).toHaveTextContent('fixture_unavailable')
    expect(screen.getByTitle('重試')).toBeInTheDocument()
    expectNoEmptyCopy()
  })

  it('keeps both errors visible when general analysis and five-angle loading fail', async () => {
    getAnalyze.mockResolvedValue({ ok: false, error: { code: 'fixture_unavailable', message: 'general timeout' } })
    fetchReport.mockRejectedValue(new Error('five-angle unavailable'))
    renderAnalyze('/analyze?coin=BTC&sample=1')
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2))
    expect(screen.getAllByRole('alert').map((alert) => alert.textContent).join(' ')).toContain('five-angle unavailable')
    expect(screen.getByText('fixture_unavailable')).toBeInTheDocument()
    expect(screen.getByTitle('重試')).toBeInTheDocument()
    expectNoEmptyCopy()
  })

  it.each(['normal', 'low_confidence'])('keeps a %s general result without either empty card', async (decisionState) => {
    getAnalyze.mockResolvedValue({ ok: true, data: {
      report: { coin: 'BTC', generated_at: 'fixture-time', decision_state: decisionState },
      evidence: [], execution_log: [],
      trust_components_aggregate: { reputation: 0.5, corroboration: 0.5, recency: 0.5, manipulation: 0 },
    } })
    renderAnalyze('/analyze?coin=BTC&sample=1')
    expect(await screen.findByLabelText('general report')).toBeInTheDocument()
    expectNoEmptyCopy()
  })
})
