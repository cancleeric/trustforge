// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { BridgeHologramProvider } from '../components/BridgeHologramContext'
import { getAnalyze, registerAnalysisQuestion } from '../lib/endpoints'
import { capabilityAnalysis } from '../test-fixtures/executionCapabilities'
import AnalyzePage from './AnalyzePage'

vi.mock('../lib/analysisWip', () => ({ ANALYSIS_FORMAL_WIP: false }))
vi.mock('../lib/endpoints', () => ({
  getAnalyze: vi.fn(), getAnalysisJob: vi.fn(), registerAnalysisQuestion: vi.fn(),
  currentNarrativeLocale: vi.fn(() => 'zh-Hant'),
}))
vi.mock('../hermes/MultiAngleOverview', () => ({ default: () => null }))
vi.mock('../components/TrustTrendSection', () => ({ default: () => null }))
vi.mock('../components/TrustRadarChart', () => ({ default: () => null }))
vi.mock('../components/EvidenceDistributionCharts', () => ({ default: () => null }))

beforeEach(() => { sessionStorage.clear(); document.cookie = 'trustforge_hermes_locale=zh-TW; Path=/' })
afterEach(() => { vi.clearAllMocks() })

function mount() {
  return render(<HermesI18nProvider><MemoryRouter initialEntries={['/analyze?focus=1&sample=1&coin=BTC&type=multi_source&q=fixture']}>
    <BridgeHologramProvider value={{ data: null, setData: vi.fn() }}><AnalyzePage embedded={false} /></BridgeHologramProvider>
  </MemoryRouter></HermesI18nProvider>)
}

describe('beginner and full report capability hosts', () => {
  it('shows the same summary once in each view without treating requested off as rules', async () => {
    const data = capabilityAnalysis()
    data.execution_capabilities!.requested.llm_mode = 'off'
    vi.mocked(getAnalyze).mockResolvedValue({ ok: true, data })
    mount()
    await waitFor(() => expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(1))
    expect(screen.getByTestId('capability-extraction')).toHaveTextContent('未知')
    expect(screen.getByText('敘事請求：關閉模型敘事')).toBeInTheDocument()
    expect(screen.getByText(/Original report limit remains/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /查看完整分析/ }))
    await waitFor(() => expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(1))
    expect(screen.getAllByRole('button', { name: '下載報告' })[0]).toBeEnabled()
    expect(screen.getByTestId('capability-extraction')).toHaveTextContent('未知')
    expect(registerAnalysisQuestion).not.toHaveBeenCalled()
    expect(document.querySelector('input[type="password"]')).toBeNull()
  })

  it('preserves the beginner report and limit when optional capability metadata is absent', async () => {
    const data = capabilityAnalysis()
    delete data.execution_capabilities
    vi.mocked(getAnalyze).mockResolvedValue({ ok: true, data })
    mount()
    await waitFor(() => expect(screen.getByRole('heading', { name: /BTC：Fixture report remains visible/ })).toBeInTheDocument())
    expect(screen.getByTestId('capability-notice')).toHaveTextContent('未提供可用的分析方式記錄')
    expect(screen.getByText(/Original report limit remains/)).toBeInTheDocument()
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(registerAnalysisQuestion).not.toHaveBeenCalled()
  })
})
