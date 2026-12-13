// @vitest-environment jsdom

import { render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { buildGalaxyModel, deriveSelected } from '../lib/hermesData'
import CurrencyGalaxy from './CurrencyGalaxy'
import StageBar from './StageBar'
import { HermesI18nProvider } from './hermesI18n'

beforeEach(() => {
  document.cookie = 'trustforge_hermes_locale=; Max-Age=0; Path=/'
})
afterEach(() => {
  document.cookie = 'trustforge_hermes_locale=; Max-Age=0; Path=/'
})

describe('source count truth across galaxy and pipeline', () => {
  it.each(['zh-TW', 'en'] as const)('%s: overview source count stays unavailable across coin and visual-weight changes', (locale) => {
    document.cookie = `trustforge_hermes_locale=${locale}; Path=/`
    const view = (selectedId: string, econ: number) => {
      const model = buildGalaxyModel(null)
      model.byId[selectedId].econ = econ
      return (
        <HermesI18nProvider>
          <CurrencyGalaxy model={model} selectedId={selectedId} hoveredId={null} focusPulse={false} onSelect={vi.fn()} onHover={vi.fn()} />
        </HermesI18nProvider>
      )
    }
    const { rerender } = render(view('btc', 100))
    const sourceRow = () => screen.getByText(locale === 'zh-TW' ? '可用來源' : 'Sources').closest('.hermes-telemetry-row')!
    expect(sourceRow()).toHaveTextContent(locale === 'zh-TW' ? '未取得' : 'Unavailable')
    expect(sourceRow()).not.toHaveTextContent(/150|\b0\b/)
    rerender(view('eth', 0))
    expect(sourceRow()).toHaveTextContent(locale === 'zh-TW' ? '未取得' : 'Unavailable')
    expect(sourceRow()).not.toHaveTextContent(/60|\b0\b/)
  })

  it('marks scan/filter metrics unavailable instead of treating unknown as zero or completed work', () => {
    const coin = buildGalaxyModel(null).coins[0]
    render(
      <HermesI18nProvider>
        <StageBar selCoin={coin} derivation={deriveSelected(coin)} selectedStage={null} onSelectStage={vi.fn()} />
      </HermesI18nProvider>,
    )
    for (const name of ['來源掃描', '可信過濾']) {
      const button = screen.getByRole('button', { name })
      expect(button).toHaveTextContent('-- 未取得')
      expect(within(button).queryByText('0')).not.toBeInTheDocument()
    }
  })

  it.each(['0', '3'])('preserves a real run metric %s instead of replacing it with unknown', (metric) => {
    const coin = buildGalaxyModel(null).coins[0]
    render(
      <HermesI18nProvider>
        <StageBar
          mode="analyze"
          selCoin={coin}
          derivation={deriveSelected(coin)}
          selectedStage={null}
          onSelectStage={vi.fn()}
          telemetry={{ runId: 'run-count-fixture', pipelineStages: [{ id: 'source_ingestion', label: '來源掃描', metric, unit: 'raw source snapshots', status: 'completed' }] }}
        />
      </HermesI18nProvider>,
    )
    const station = screen.getByRole('button', { name: '來源掃描' })
    expect(within(station).getByText(metric)).toBeInTheDocument()
    expect(station).toHaveTextContent('raw source snapshots')
    expect(station).not.toHaveTextContent('未取得')
  })
})
