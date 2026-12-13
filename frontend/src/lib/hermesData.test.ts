import { describe, expect, it } from 'vitest'
import { buildGalaxyModel, COMPONENT_WEIGHTS, deriveSelected, GALAXY_IDENTITIES } from './hermesData'
import type { OverviewData } from './types'

describe('Hermes competition galaxy', () => {
  it('contains exactly the official five-coin pool', () => {
    expect(GALAXY_IDENTITIES.map((coin) => coin.name)).toEqual(['BTC', 'ETH', 'SOL', 'BNB', 'XRP'])
    expect(GALAXY_IDENTITIES.find((coin) => coin.orbit === 'core')?.name).toBe('BTC')
  })

  it('maps overview scores by coin without leaking fiat design placeholders', () => {
    const overview = {
      coins: [
        { coin: 'BTC', trust_score: 0.61, manip_score: 0.1 },
        { coin: 'ETH', trust_score: 0.58, manip_score: 0.2 },
      ],
    } as OverviewData
    const model = buildGalaxyModel(overview)
    expect(model.byId.btc.score).toBe(61)
    expect(model.byId.eth.score).toBe(58)
    expect(model.coins).toHaveLength(5)
    expect(model.byId.usd).toBeUndefined()
  })

  it('uses the production trust scoring coefficients', () => {
    expect(COMPONENT_WEIGHTS).toEqual([50, 25, 15, 40])
  })
})

describe('source scan counts require execution evidence', () => {
  it('does not turn economic visual weight into scan/filter counts or template sources', () => {
    const coin = buildGalaxyModel(null).coins[0]
    for (const econ of [0, 48, 100]) {
      const derived = deriveSelected({ ...coin, econ })
      expect(derived.scanned).toBeNull()
      expect(derived.passedCount).toBeNull()
      expect(derived.stageMetrics.scan.metric).toBeNull()
      expect(derived.stageMetrics.filter.metric).toBeNull()
      expect(derived.scanItems).toEqual([])
      expect(derived.passedItems).toEqual([])
      expect(derived.droppedItems).toEqual([])
      expect(derived.steps.some((step) => /sources scanned|passed reputation/.test(step.text))).toBe(false)
    }
  })
})
