// @vitest-environment jsdom
import { act, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getHistory } from '../lib/endpoints'
import type { TrustHistoryEntry } from '../lib/types'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import TrustTrendSection from './TrustTrendSection'

vi.mock('../lib/endpoints', () => ({ getHistory: vi.fn() }))
vi.mock('./TrustHistoryChart', () => ({ default: ({ history }: { history: TrustHistoryEntry[] }) => <div data-testid="chart">{JSON.stringify(history)}</div> }))
const request = vi.mocked(getHistory)
function point(date: string, trust_score = 0): TrustHistoryEntry {
  return { date, coin: 'BTC', trust_score, calibrated_confidence: 0.9, decision_state: 'normal', direction: 'neutral', generated_at: `${date}T00:00:00Z` }
}
function result(history: TrustHistoryEntry[], coin = 'BTC'): Awaited<ReturnType<typeof getHistory>> {
  return { ok: true, data: { coin, days: 7, history } }
}
function node(coin = 'BTC') { return <HermesI18nProvider><TrustTrendSection coin={coin} /></HermesI18nProvider> }
beforeEach(() => {
  request.mockReset()
  document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
})
describe('independent seven-day history', () => {
  it.each([0, 1, 2, 3])('renders only %s actual points with honest baseline and sparse states', async count => {
    const history = ['2026-12-08', '2026-12-10', '2026-12-14'].slice(0, count).map(date => point(date))
    request.mockResolvedValue(result(history))
    render(node())
    if (count === 0) {
      expect(await screen.findByText(/BTC 在此查詢範圍內尚無歷史快照/)).toBeInTheDocument()
      expect(screen.queryByTestId('chart')).toBeNull()
    } else {
      const chart = await screen.findByTestId('chart')
      expect(JSON.parse(chart.textContent!)).toEqual(history)
      expect(screen.getByText(`實際快照日期（UTC）：2026-12-08 至 ${history.at(-1)!.date}；${count} 筆。`)).toBeInTheDocument()
    }
    expect(request).toHaveBeenCalledWith({ coin: 'BTC', days: 7 }, expect.any(AbortSignal))
    expect(screen.queryByText('尚無對比基準') !== null).toBe(count < 2)
    expect(screen.queryByRole('status') !== null).toBe(count === 1 || count === 2)
    expect(screen.getByText(/沿用 0–1 單位/)).toBeInTheDocument()
    expect(screen.queryByText(/較昨日/)).toBeNull()
    if (count >= 2) {
      expect(screen.getByText(/BTC 信任分數: 0.00/)).toHaveTextContent('→ 0.00')
      expect(screen.getByText(/較前次快照/)).toHaveTextContent(history[count - 2].date)
    }
  })
  it.each(['rate_limited', 'history_read_failed', 'parse_error'])('keeps %s as an error rather than empty or zero history', async code => {
    request.mockResolvedValue({ ok: false, error: { code, message: `fixture ${code}` } })
    render(node())
    expect(await screen.findByRole('alert')).toHaveTextContent(code)
    expect(screen.queryByText(/尚無歷史快照|尚無對比基準/)).toBeNull()
    expect(screen.queryByTestId('chart')).toBeNull()
  })
  it('aborts the prior coin, ignores its late response, and hides the previous series while loading', async () => {
    let finish!: (value: Awaited<ReturnType<typeof getHistory>>) => void
    request.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    request.mockResolvedValueOnce(result([point('2026-12-14', 0.7)], 'ETH'))
    const view = render(node())
    expect(screen.getByText('信任歷史載入中…')).toBeInTheDocument()
    const signal = request.mock.calls[0][1]!
    view.rerender(node('ETH'))
    expect(signal.aborted).toBe(true)
    expect(await screen.findByTestId('chart')).toHaveTextContent('0.7')
    await act(async () => { finish(result([point('2026-12-08', 0.1)])) })
    expect(screen.getByTestId('chart')).not.toHaveTextContent('0.1')
    expect(request).toHaveBeenLastCalledWith({ coin: 'ETH', days: 7 }, expect.any(AbortSignal))
  })
  it('localizes the independent window and labels invalid dates as unknown without inventing dates', async () => {
    document.cookie = 'trustforge_hermes_locale=en; path=/'
    request.mockResolvedValue(result([point('invalid')]))
    render(node())
    expect(await screen.findByText('Actual snapshot dates (UTC): valid dates not provided; 1 points.')).toBeInTheDocument()
    expect(screen.getByText('No comparison baseline yet')).toBeInTheDocument()
    expect(screen.getByText(/today and the preceding six UTC dates/)).toBeInTheDocument()
    expect(screen.getByText(/comparability with this question or run cannot be confirmed/)).toBeInTheDocument()
  })
})
