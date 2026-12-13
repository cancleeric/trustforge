// @vitest-environment jsdom
import { describe, it, expect, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import HermesBeginnerNarrative from './HermesBeginnerNarrative'
import type { AnalyzeData } from '../lib/types'
import { HermesI18nProvider } from '../hermes/hermesI18n'

const report = {
  coin: 'BTC', question: 'Original report question', market_judgment: 'Reported conclusion',
  generated_at: '2026-12-14T01:00:00Z', confidence: 0.73, decision_state: 'abstain',
  key_basis: [{ claim: 'Reported reason', explanation: 'Explanation' }], facts: [], inferences: [],
  limits: ['Reported limit', 'Another limit'], could_flip: ['More evidence'], contrarian: [],
}
const data = { report, execution: { run_id: 'real-run-1' } } as unknown as AnalyzeData
function mount(value: AnalyzeData | null = null, coin = 'BTC') {
  return render(<HermesI18nProvider><HermesBeginnerNarrative data={value} coin={coin} /></HermesI18nProvider>)
}
beforeEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; path=/' })

describe('home report progressive disclosure', () => {
  it('shows no conclusion, recommendation, or navigation CTA without a real report', () => {
    const view = mount()
    expect(screen.getByText(/尚未有這個幣的已查看分析結果/)).toBeInTheDocument()
    expect(view.container.querySelector('button, a, details')).toBeNull()
    expect(view.container).not.toHaveTextContent('訊號乾淨')
  })
  it('uses the report conclusion, evidence and limits with the original run/time/question', () => {
    mount(data)
    const region = screen.getByRole('region', { name: '最近查看的報告' })
    expect(region).toHaveTextContent('Reported conclusion')
    expect(region).toHaveTextContent('Reported reason')
    expect(region).toHaveTextContent('Reported limit')
    expect(region).toHaveTextContent('Original report question')
    expect(region).toHaveTextContent('2026-12-14T01:00:00Z')
    expect(region).toHaveTextContent('real-run-1')
    expect(region).toHaveTextContent('資料不足，暫不判定')
    const details = region.querySelector('details')!
    expect(details.open).toBe(false)
    fireEvent.click(screen.getByText('展開報告依據與限制'))
    expect(details.open).toBe(true)
    expect(details).toHaveTextContent('Another limit')
  })
  it('hosts the actual raw report score and independent coin history in the narrow summary', () => {
    const { container } = mount({ ...data, report: { ...data.report, confidence: 0 } })
    const context = screen.getByTestId('score-context')
    expect(context).toHaveClass('[@media(width>900px)]:hidden')
    expect(context).toHaveTextContent('信任分數: 0 / 100')
    expect(context).toHaveTextContent('報告時間：2026-12-14T01:00:00Z')
    expect(container.querySelector('a')).toHaveAttribute('href', '/history?coin=BTC&days=7')
  })
  it('does not reuse BTC conclusions for another coin', () => {
    const view = mount(data, 'ETH')
    expect(view.container).not.toHaveTextContent('Reported conclusion')
    expect(screen.getByText(/尚未有這個幣的已查看分析結果/)).toBeInTheDocument()
  })
  it('does not invent reasons or limits when a real report omits them', () => {
    mount({ ...data, report: { ...data.report, key_basis: [], facts: [], inferences: [], limits: [] } })
    expect(screen.getAllByText('這份報告未提供判斷依據。').length).toBeGreaterThan(0)
    expect(screen.getAllByText('這份報告未列明限制，不代表沒有不確定性。').length).toBeGreaterThan(0)
    expect(screen.queryByText(/訊號乾淨|不需處置/)).toBeNull()
  })
  it('localizes the unknown state', () => {
    document.cookie = 'trustforge_hermes_locale=en; path=/'
    mount()
    expect(screen.getByRole('region', { name: 'Last viewed report' })).toHaveTextContent('No viewed analysis result for this coin yet')
  })
})
