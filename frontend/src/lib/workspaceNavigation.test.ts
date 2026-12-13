import { describe, expect, it } from 'vitest'
import { COMPARISON_NAMES, CONTEXTUAL_NAVIGATION, SECONDARY_NAVIGATION, WORKSPACE_NAVIGATION, navigationGroup, navigationPurpose } from './workspaceNavigation'

describe('WP06 shared navigation contract', () => {
  it('keeps routes unique and the peer query outside embedded modules', () => {
    const routes = [...WORKSPACE_NAVIGATION, ...CONTEXTUAL_NAVIGATION, ...SECONDARY_NAVIGATION].map(({ to }) => to)
    expect(new Set(routes).size).toBe(routes.length)
    expect(WORKSPACE_NAVIGATION.some(({ to }) => String(to) === '/peer-metrics')).toBe(false)
    expect(navigationGroup('/compare')).toBe('core')
    expect(SECONDARY_NAVIGATION.find(({ to }) => to === '/peer-metrics')?.surfaces).toEqual(['header'])
    expect(navigationGroup('/peer-metrics')).toBe('secondary')
    expect(CONTEXTUAL_NAVIGATION.map(({ to }) => to)).toContain('/plan')
    expect(navigationGroup('/compare/unknown')).toBeUndefined()
    expect(navigationPurpose('/compare/unknown', 'en')).toBeUndefined()
  })

  it.each(['zh-TW', 'en'] as const)('names two distinct comparison purposes in %s', (locale) => {
    expect(COMPARISON_NAMES.compare[locale]).not.toBe(COMPARISON_NAMES.peer[locale])
    expect(navigationPurpose('/compare', locale)).toBeTruthy()
    expect(navigationPurpose('/peer-metrics', locale)).toBeTruthy()
    expect(navigationPurpose('/compare', locale)).not.toBe(navigationPurpose('/peer-metrics', locale))
  })
})
