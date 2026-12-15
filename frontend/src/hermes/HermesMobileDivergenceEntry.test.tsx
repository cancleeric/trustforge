// @vitest-environment jsdom
import { render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import HermesMobileDivergenceEntry from './HermesMobileDivergenceEntry'
import { HermesI18nProvider } from './hermesI18n'
import { buildGalaxyModel, deriveSelected } from '../lib/hermesData'

beforeEach(() => {
  document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
})

describe('HermesMobileDivergenceEntry', () => {
  it('does not interpolate a null divergence into the mobile summary', () => {
    const coin = buildGalaxyModel(null).coins[0]
    render(
      <HermesI18nProvider>
        <HermesMobileDivergenceEntry derivation={deriveSelected(coin)} onOpen={vi.fn()} />
      </HermesI18nProvider>,
    )

    expect(screen.getByText('尚未取得跨來源訊號')).toBeInTheDocument()
    expect(screen.queryByText(/null/)).not.toBeInTheDocument()
  })
})
