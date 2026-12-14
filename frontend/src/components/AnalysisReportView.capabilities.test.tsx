// @vitest-environment jsdom
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { capabilityAnalysis, renderingCapabilities } from '../test-fixtures/executionCapabilities'
import { downloadFile } from '../lib/reportArtifacts'
import AnalysisReportView from './AnalysisReportView'

vi.mock('./TrustTrendSection', () => ({ default: () => null }))
vi.mock('./TrustRadarChart', () => ({ default: () => null }))
vi.mock('./EvidenceDistributionCharts', () => ({ default: () => null }))
vi.mock('../lib/reportArtifacts', async original => ({
  ...await original<typeof import('../lib/reportArtifacts')>(), downloadFile: vi.fn(),
}))

afterEach(() => { vi.clearAllMocks(); document.cookie = 'trustforge_hermes_locale=zh-TW; Path=/' })

describe('full report capability host', () => {
  it('keeps one unknown-safe summary, original downloads, citations and limits', async () => {
    const data = capabilityAnalysis()
    data.execution_capabilities = { schema_version: 99, reason_codes: ['canary-private'] } as never
    const before = JSON.stringify(data)
    const { container } = render(<HermesI18nProvider><MemoryRouter><AnalysisReportView data={data} /></MemoryRouter></HermesI18nProvider>)
    expect(screen.getAllByTestId('execution-capabilities-summary')).toHaveLength(1)
    expect(screen.getByText('Fixture report remains visible')).toBeInTheDocument()
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(document.body).not.toHaveTextContent('canary-private')
    fireEvent.click(screen.getAllByRole('button', { name: '下載報告' })[0])
    expect(downloadFile).toHaveBeenCalledWith('execution-btc-report.md', expect.stringContaining('Original report limit remains'), 'text/markdown;charset=utf-8')
    expect(screen.getAllByRole('button', { name: '下載證據' })[0]).toBeEnabled()
    expect(screen.getAllByRole('button', { name: '下載執行紀錄' })[0]).toBeEnabled()
    const technical = container.querySelector('#technical-analysis') as HTMLDetailsElement
    technical.open = true
    fireEvent.click(screen.getByRole('tab', { name: '限制與反轉' }))
    expect(screen.getByText('Original report limit remains')).toBeInTheDocument()
    const evidence = container.querySelector('#evidence-list') as HTMLDetailsElement
    evidence.open = true
    fireEvent(evidence, new Event('toggle'))
    expect(await within(evidence).findByRole('cell', { name: 'Fixture citation remains' })).toBeInTheDocument()
    expect(JSON.stringify(data)).toBe(before)
  })

  it('does not use the execution panel legacy-run fallback as a true binding reference', () => {
    const data = capabilityAnalysis()
    delete data.execution
    data.execution_capabilities = renderingCapabilities('provided-reference')
    render(<HermesI18nProvider><MemoryRouter><AnalysisReportView data={data} /></MemoryRouter></HermesI18nProvider>)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('模型處理')
    expect(screen.queryByTestId('capability-notice')).toBeNull()
  })

  it('marks a real same-domain conflict unknown while retaining report content', () => {
    const data = capabilityAnalysis()
    data.execution_capabilities = renderingCapabilities('execution-other')
    render(<HermesI18nProvider><MemoryRouter><AnalysisReportView data={data} /></MemoryRouter></HermesI18nProvider>)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(screen.getByTestId('capability-notice')).toHaveTextContent('執行引用與這份回應不一致')
    expect(screen.getByText('Fixture report remains visible')).toBeInTheDocument()
  })
})
