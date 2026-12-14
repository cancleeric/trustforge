// @vitest-environment jsdom
import { render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { BridgeHologramProvider } from '../components/BridgeHologramContext'
import { getComparisonSnapshot, registerAnalysisComparison } from '../lib/endpoints'
import type { ComparisonAnalyzeData } from '../lib/types'
import { capabilityAnalysis, currentCapabilities, renderingCapabilities } from '../test-fixtures/executionCapabilities'
import ComparePage from './ComparePage'

vi.mock('../lib/endpoints', () => ({ getComparisonSnapshot: vi.fn(), registerAnalysisComparison: vi.fn() }))
vi.mock('../components/TrustTrendSection', () => ({ default: () => null }))
vi.mock('../components/TrustRadarChart', () => ({ default: () => null }))
vi.mock('../components/EvidenceDistributionCharts', () => ({ default: () => null }))

afterEach(() => { vi.clearAllMocks(); document.cookie = 'trustforge_hermes_locale=zh-TW; Path=/' })

function comparison(): ComparisonAnalyzeData {
  const a = capabilityAnalysis('ETH', 'execution+a')
  const b = capabilityAnalysis('BTC', 'execution+b')
  return {
    version: 'fixture', report_a: a.report, report_b: b.report,
    evidence_a: a.evidence, evidence_b: b.evidence,
    trust_radar_a: a.trust_radar, trust_radar_b: b.trust_radar,
    trust_components_aggregate_a: a.trust_components_aggregate,
    trust_components_aggregate_b: b.trust_components_aggregate,
    price_provenance_a: {}, price_provenance_b: {}, execution_log: [],
    execution: { ...a.execution!, run_id: 'execution+a+execution+b' },
    execution_capabilities_a: renderingCapabilities('execution+a'),
    execution_capabilities_b: { ...renderingCapabilities('execution+b'), narration: { status: 'cached', model_invoked: null } },
  }
}

function mount(data: ComparisonAnalyzeData) {
  vi.mocked(getComparisonSnapshot).mockResolvedValue({ ok: true, data })
  return render(<HermesI18nProvider><MemoryRouter initialEntries={['/compare?coin=ETH&coin2=BTC&q=fixture']}>
    <BridgeHologramProvider value={{ data: null, setData: vi.fn() }}><ComparePage /></BridgeHologramProvider>
  </MemoryRouter></HermesI18nProvider>)
}

describe('actual comparison capability mapping', () => {
  it('pairs each side with its own projection and does not compare side IDs to a composite', async () => {
    // Positive statuses are UI-only fixtures; current producer actuals remain unknown.
    const data = comparison()
    const before = JSON.stringify(data)
    mount(data)
    await waitFor(() => expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(2))
    expect(screen.getByText('幣種 A · ETH')).toBeInTheDocument()
    expect(screen.getByText('幣種 B · BTC')).toBeInTheDocument()
    const [a, b] = screen.getAllByTestId('execution-capabilities-summary')
    expect(within(a).getByTestId('capability-narration')).toHaveTextContent('模型處理')
    expect(within(b).getByTestId('capability-narration')).toHaveTextContent('重用既有結果')
    expect(screen.queryByText(/執行引用與這份回應不一致/)).toBeNull()
    expect(registerAnalysisComparison).not.toHaveBeenCalled()
    expect(JSON.stringify(data)).toBe(before)
  })

  it('does not borrow another side capability when one optional field is missing', async () => {
    const data = comparison()
    delete data.execution_capabilities_b
    mount(data)
    await waitFor(() => expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(2))
    const [a, b] = screen.getAllByTestId('execution-capabilities-summary')
    expect(within(a).getByTestId('capability-narration')).toHaveTextContent('模型處理')
    expect(within(b).getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(within(b).getByTestId('capability-notice')).toHaveTextContent('未提供可用的分析方式記錄')
  })

  it('keeps both actuals unknown for an explicitly ambiguous shared execution', async () => {
    const data = comparison()
    for (const side of ['execution_capabilities_a', 'execution_capabilities_b'] as const) {
      data[side] = { ...currentCapabilities(), reason_codes: ['ambiguous_execution_scope', 'result_adoption_unverified'] }
    }
    mount(data)
    await waitFor(() => expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(2))
    for (const summary of screen.getAllByTestId('execution-capabilities-summary')) {
      expect(within(summary).getByTestId('capability-narration')).toHaveTextContent('未知')
      expect(summary).toHaveTextContent('共用執行記錄無法歸屬')
      expect(summary).toHaveTextContent('敘事請求：未知')
    }
  })
})
