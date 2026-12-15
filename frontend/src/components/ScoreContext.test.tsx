// @vitest-environment jsdom
import { render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ScoreContext from './ScoreContext'
import HermesRightRail from '../hermes/HermesRightRail'
import { buildGalaxyModel, deriveSelected } from '../lib/hermesData'
import type { Report } from '../lib/types'
import { HermesI18nProvider } from '../hermes/hermesI18n'

beforeEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; path=/' })
function mount(score: number | null | undefined, generatedAt?: string) {
  return render(<HermesI18nProvider><ScoreContext showScore score={score} generatedAt={generatedAt} coin="ETH" /></HermesI18nProvider>)
}
describe('displayed score context', () => {
  it.each([[0, '低信任'], [49.99, '低信任'], [50, '中度信任'], [74.99, '中度信任'], [75, '高信任'], [100, '高信任']] as const)('uses the existing band for %s without changing the score', (score, band) => {
    mount(score, '2020-01-01T00:00:00Z')
    expect(screen.getByText(`本分數的介面區間: ${band}`)).toBeInTheDocument()
    expect(screen.getByText(`信任分數: ${score} / 100`)).toBeInTheDocument()
    expect(screen.getByText('報告時間：2020-01-01T00:00:00Z')).toBeInTheDocument()
  })
  it.each([null, undefined, NaN])('keeps missing scores unknown (%s)', score => {
    mount(score, 'invalid-time')
    expect(screen.getByText('信任分數: — / 100')).toBeInTheDocument()
    expect(screen.getByText('本分數的介面區間: 未提供')).toBeInTheDocument()
    expect(screen.getByText('報告時間：未提供')).toBeInTheDocument()
  })
  it.each(['2026-02-30T00:00:00Z', '2026-02-29T00:00:00Z', '2026-04-31T00:00:00Z', '2026-02-30T08:00:00+08:00'])('treats impossible calendar timestamp %s as unknown', generatedAt => {
    mount(0, generatedAt)
    expect(screen.getByText('報告時間：未提供')).toBeInTheDocument()
    expect(screen.getByText('信任分數: 0 / 100')).toBeInTheDocument()
  })
  it.each(['2026-02-28T00:00:00Z', '2024-02-29T00:00:00Z', '2024-02-29T00:30:00+08:00', '2024-02-29T23:30:00-08:00', '2000-02-29T00:00:00Z', '2020-01-01T00:00:00Z'])('preserves valid calendar timestamp %s verbatim', generatedAt => {
    mount(75, generatedAt)
    expect(screen.getByText(`報告時間：${generatedAt}`)).toBeInTheDocument()
  })
  it('provides a coin-specific independent history link without invoking an analysis or fetching history', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    try {
      mount(0)
      expect(screen.getByRole('link', { name: '查看 ETH 獨立七日歷史' })).toHaveAttribute('href', '/history?coin=ETH&days=7')
      expect(screen.getByText(/無法確認與本問題／本次 run 同口徑/)).toBeInTheDocument()
      expect(fetch).not.toHaveBeenCalled()
    } finally { vi.unstubAllGlobals() }
  })
  it('localizes bands, source time, and history limitations', () => {
    document.cookie = 'trustforge_hermes_locale=en; path=/'
    mount(75)
    expect(screen.getByText('UI band for this score: HIGH TRUST')).toBeInTheDocument()
    expect(screen.getByText('Report time: Not provided')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'View independent seven-day history for ETH' })).toHaveAttribute('href', '/history?coin=ETH&days=7')
    expect(screen.getByText(/not risk probabilities/)).toBeInTheDocument()
  })
})


describe('actual right-rail score host', () => {
  function rail(showScoreContext = true) {
    const coin = buildGalaxyModel(null).coins[1]
    const report = { coin: 'ETH', confidence: 0, generated_at: '2020-02-01T00:00:00Z' } as Report
    return render(<HermesI18nProvider><HermesRightRail reportRequired report={report} selCoin={coin} components={[]} derivation={deriveSelected(coin)} displayScore={0} onOpenComposite={() => {}} onOpenDivergence={() => {}} showScoreContext={showScoreContext} /></HermesI18nProvider>)
  }
  it('uses the same displayed zero and its own old report time rather than overview fallback', () => {
    rail()
    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('0')
    const context = screen.getByTestId('score-context')
    expect(context).toHaveTextContent('本分數的介面區間: 低信任')
    expect(context).toHaveTextContent('報告時間：2020-02-01T00:00:00Z')
    expect(context.querySelector('a')).toHaveAttribute('href', '/history?coin=ETH&days=7')
  })
  it('lets report-view hosts suppress the duplicate rail context and history entry', () => {
    rail(false)
    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('0')
    expect(screen.queryByTestId('score-context')).toBeNull()
    expect(screen.queryByRole('link', { name: '查看 ETH 獨立七日歷史' })).toBeNull()
  })
})

describe('right rail without live overview data', () => {
  it('never shows fallback scores, components, or synthetic divergence', () => {
    const coin = buildGalaxyModel(null).coins[0]
    render(
      <HermesI18nProvider>
        <HermesRightRail
          reportRequired
          selCoin={coin}
          components={[]}
          derivation={deriveSelected(coin)}
          displayScore={59}
          onOpenComposite={vi.fn()}
          onOpenDivergence={vi.fn()}
        />
      </HermesI18nProvider>,
    )

    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('—')
    expect(screen.getByText('無即時資料')).toBeInTheDocument()
    expect(screen.queryByTestId('score-context')).toBeNull()
    expect(screen.queryByTestId('right-rail-component-reputation')).toBeNull()
    expect(screen.queryByText(/59|57|63|51|Δ/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '跨來源分歧：尚無即時快照，不顯示信任分。；點擊查看' })).toBeDisabled()
  })
})
