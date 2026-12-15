// @vitest-environment jsdom

// #1433：商用 dashboard 的結果保留 transition tests——替换分析 pending 或
// 失敗時，上一份完整結果不得被清空或部分覆寫（AC1/AC2）。
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { BridgeHologramProvider } from '../components/BridgeHologramContext'
import { getAnalysisJob, registerAnalysisQuestion } from '../lib/endpoints'
import type { AnalyzeData } from '../lib/types'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import AnalyzePage from './AnalyzePage'

vi.mock('../lib/analysisWip', () => ({ ANALYSIS_FORMAL_WIP: false }))
vi.mock('../lib/multiAngleEndpoints', async (original) => ({
  ...await original<typeof import('../lib/multiAngleEndpoints')>(),
  fetchMultiAngleReport: vi.fn().mockResolvedValue({ multi_angle: null }),
}))
vi.mock('../components/AnalysisReportView', () => ({
  default: ({ data }: { data: AnalyzeData }) => (
    <div aria-label="analysis report">{`${data.report.coin}:${data.execution?.run_id}`}</div>
  ),
}))

vi.mock('../lib/endpoints', () => ({
  getAnalyze: vi.fn().mockResolvedValue({ ok: false, error: { code: 'timeout', message: 'timeout' } }),
  currentNarrativeLocale: vi.fn(() => 'zh-Hant'),
  registerAnalysisQuestion: vi.fn(),
  getAnalysisJob: vi.fn(),
}))

function analysisResult(coin: string, runId: string): AnalyzeData {
  return {
    report: { coin, generated_at: runId, calibrated_confidence: 0.5, confidence: 0.5, decision_state: 'normal' },
    evidence: [],
    execution_log: [],
    trust_components_aggregate: { reputation: 0.5, corroboration: 0.5, recency: 0.5, manipulation: 0 },
    execution: { run_id: runId, nodes: [] },
  } as unknown as AnalyzeData
}

function formalReceipt(questionId: string, jobId: string) {
  return {
    schema_version: 'formal-run-receipt/v1' as const,
    receipt_id: `frc_${questionId}`,
    question_id: questionId,
    job_id: jobId,
    result_id: `result_${jobId}`,
    state: 'accepted' as const,
    origin: 'manual' as const,
    disposition: 'created' as const,
    locale: 'zh-Hant' as const,
    created_at: '2026-12-09T08:00:00Z',
    expires_at: null,
    fingerprint_version: 'analysis-question/v1' as const,
  }
}

function jobRow(jobId: string, state: string, result: AnalyzeData | null, question: string) {
  return {
    ok: true as const,
    data: {
      job_id: jobId, state, current_stage: state === 'completed' ? 'report_delivery' : 'source_ingestion',
      coin: 'BTC', mode: 'risk', question, error: state === 'failed' ? 'boom' : null,
      origin: 'manual' as const, priority: 0, queue_position: state === 'queued' ? 1 : null, result,
    },
  }
}

function renderAnalyze(path: string) {
  return render(
    <HermesI18nProvider>
      <MemoryRouter initialEntries={[path]}>
        <BridgeHologramProvider value={{ data: null, setData: vi.fn() }}>
          <AnalyzePage embedded={false} />
        </BridgeHologramProvider>
      </MemoryRouter>
    </HermesI18nProvider>,
  )
}

const PRIOR_RESULT = analysisResult('BTC', 'run-prior')

async function renderWithCompletedPriorResult() {
  vi.mocked(getAnalysisJob).mockImplementation((jobId: string) =>
    Promise.resolve(
      jobId === 'job-prior'
        ? jobRow('job-prior', 'completed', PRIOR_RESULT, 'first')
        : jobRow(jobId, 'queued', null, 'second'),
    ) as never,
  )
  renderAnalyze('/analyze?coin=BTC&type=multi_source&mode=risk&q=first&job=job-prior')
  await waitFor(() => expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-prior'))
}

async function startReplacementRun() {
  vi.mocked(registerAnalysisQuestion).mockResolvedValue({ ok: true, data: formalReceipt('question-2', 'job-next') } as never)
  const resubmit = await screen.findByRole('button', { name: /立即重新分析/ })
  await waitFor(() => expect(resubmit).not.toBeDisabled())
  fireEvent.click(resubmit)
  fireEvent.click(screen.getByRole('button', { name: '確認執行' }))
  await waitFor(() => expect(registerAnalysisQuestion).toHaveBeenCalled())
}

describe('AnalyzePage complete-result preservation (#1433)', () => {
  beforeEach(() => {
    sessionStorage.clear()
    document.cookie = 'trustforge_hermes_locale=; expires=Thu, 01 Jan 1970 00:00:00 UTC'
  })
  afterEach(() => {
    vi.clearAllMocks()
  })

  it('keeps the prior complete result visible while a replacement analysis is pending', async () => {
    await renderWithCompletedPriorResult()
    await startReplacementRun()

    // Replacement is pending (job-next stays queued): the prior report must
    // remain on screen with the inline pending indicator — never blanked.
    await waitFor(() => expect(document.querySelector('.hermes-analysis-pending')).not.toBeNull())
    expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-prior')
  })

  it('surfaces a failed replacement without destroying the prior complete result', async () => {
    await renderWithCompletedPriorResult()
    vi.mocked(getAnalysisJob).mockImplementation((jobId: string) =>
      Promise.resolve(
        jobId === 'job-prior'
          ? jobRow('job-prior', 'completed', PRIOR_RESULT, 'first')
          : jobRow(jobId, 'failed', null, 'second'),
      ) as never,
    )
    await startReplacementRun()

    // Replacement failure is visible beside the retained report; it does not
    // add a transport retry that could change the existing formal-run contract.
    await waitFor(() => expect(document.querySelector('.hermes-analysis-pending')).toBeNull())
    expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-prior')
    expect(screen.getByRole('alert')).toHaveTextContent('服務異常')
    expect(screen.getByRole('alert')).toHaveTextContent('目前保留顯示上一份分析結果')
    expect(screen.queryByTitle('重試')).toBeNull()
  })

  it('keeps the prior result and offers a new request on a retained terminal 429', async () => {
    await renderWithCompletedPriorResult()
    vi.mocked(registerAnalysisQuestion).mockResolvedValueOnce({
      ok: false, error: { code: 'analysis_budget_unavailable', message: 'budget' },
    } as never)
    const resubmit = await screen.findByRole('button', { name: /立即重新分析/ })
    await waitFor(() => expect(resubmit).not.toBeDisabled())
    fireEvent.click(resubmit)
    fireEvent.click(screen.getByRole('button', { name: '確認執行' }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('今日正式分析預算已用盡')
    expect(alert).toHaveTextContent('目前保留顯示上一份分析結果')
    expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-prior')
    expect(screen.queryByRole('button', { name: /重新嘗試/ })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '建立新請求' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('確認執行正式分析')
  })

  it('keeps the prior result and same-key retry on a retained 503 authority failure', async () => {
    await renderWithCompletedPriorResult()
    vi.mocked(registerAnalysisQuestion).mockResolvedValueOnce({
      ok: false, error: { code: 'idempotency_unavailable', message: 'authority down' },
    } as never)
    const resubmit = await screen.findByRole('button', { name: /立即重新分析/ })
    await waitFor(() => expect(resubmit).not.toBeDisabled())
    fireEvent.click(resubmit)
    fireEvent.click(screen.getByRole('button', { name: '確認執行' }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('正式分析暫時不可用')
    expect(alert).toHaveTextContent('目前保留顯示上一份分析結果')
    expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-prior')
    expect(screen.getByRole('button', { name: /重新嘗試/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '建立新請求' })).not.toBeInTheDocument()
  })

  it('swaps to the replacement result only once it completes', async () => {
    await renderWithCompletedPriorResult()
    vi.mocked(getAnalysisJob).mockImplementation((jobId: string) =>
      Promise.resolve(
        jobId === 'job-prior'
          ? jobRow('job-prior', 'completed', PRIOR_RESULT, 'first')
          : jobRow(jobId, 'completed', analysisResult('BTC', 'run-next'), 'second'),
      ) as never,
    )
    await startReplacementRun()

    await waitFor(() => expect(screen.getByLabelText('analysis report')).toHaveTextContent('BTC:run-next'))
  })
})
