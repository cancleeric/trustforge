import { describe, expect, it } from 'vitest'
import { summarizeSourceFreshness } from './sourceFreshness'
import type { FreshnessEntry, StatusData } from './types'

const entry = (source: string, coin: string, status: FreshnessEntry['status']): FreshnessEntry => ({
  source, coin, status, fetched_at: status === 'missing' ? null : 1_700_000_000,
  age_seconds: status === 'missing' ? null : 60,
})
const data = (entries: FreshnessEntry[]): StatusData => ({
  version: 'test', uptime_seconds: 1, bedrock_capable: false, live_token_set: false,
  cache_backend: { name: 'test', connected: true, primary_connected: true, active_backend: 'test', degraded: false },
  freshness: { fresh: 999, stale: 999, missing: 999, entries },
})

describe('coin source snapshot cells', () => {
  it('counts only the selected coin entries, not global counters or providers', () => {
    const input = data([entry('one', 'BTC', 'fresh'), entry('two', 'BTC', 'stale'), entry('three', 'BTC', 'missing'), entry('one', 'ETH', 'fresh')])
    const before = JSON.stringify(input)
    expect(summarizeSourceFreshness(input, 'btc')).toEqual({ state: 'ready', coin: 'BTC', fresh: 1, stale: 1, missing: 1, total: 3, degraded: false })
    expect(summarizeSourceFreshness(input, 'eth')).toEqual({ state: 'ready', coin: 'ETH', fresh: 1, stale: 0, missing: 0, total: 1, degraded: false })
    expect(JSON.stringify(input)).toBe(before)
  })

  it('keeps legitimate zero fresh/stale counts when tracked cells are missing', () => {
    expect(summarizeSourceFreshness(data([entry('one', 'BTC', 'missing'), entry('two', 'BTC', 'missing')]), 'BTC'))
      .toMatchObject({ state: 'ready', fresh: 0, stale: 0, missing: 2, total: 2 })
  })

  it('does not synthesize zero counts when data, matrix, or the selected coin is absent', () => {
    expect(summarizeSourceFreshness(null, 'BTC')).toMatchObject({ state: 'unknown', reason: 'unavailable' })
    expect(summarizeSourceFreshness(data([]), 'BTC')).toMatchObject({ state: 'unknown', reason: 'untracked' })
    expect(summarizeSourceFreshness(data([entry('one', 'BTC', 'fresh')]), 'DOGE')).toMatchObject({ state: 'unknown', reason: 'untracked' })
  })

  it.each(['BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'ARB'])('derives %s without hard-coded source totals', coin => {
    const input = data([entry('one', coin, 'fresh'), entry('two', coin, 'missing')])
    expect(summarizeSourceFreshness(input, coin)).toMatchObject({ state: 'ready', total: 2, fresh: 1, missing: 1 })
  })

  it.each(['fresh', 'missing'] as const)('rejects duplicate cells rather than inflating %s counts', status => {
    expect(summarizeSourceFreshness(data([entry('one', 'BTC', 'fresh'), entry('one', 'btc', status)]), 'BTC'))
      .toMatchObject({ state: 'unknown', reason: 'invalid' })
  })

  it.each([
    { source: '' }, { source: ' one ' }, { status: 'unknown' },
    { fetched_at: Number.NaN }, { fetched_at: Number.POSITIVE_INFINITY }, { fetched_at: -1 },
    { age_seconds: -1 }, { age_seconds: Number.POSITIVE_INFINITY }, { fetched_at: null },
  ])('rejects malformed selected cells %j', changes => {
    const malformed = { ...entry('one', 'BTC', 'fresh'), ...changes } as FreshnessEntry
    expect(summarizeSourceFreshness(data([malformed]), 'BTC')).toMatchObject({ state: 'unknown', reason: 'invalid' })
  })

  it('rejects a missing cell carrying a claimed timestamp', () => {
    expect(summarizeSourceFreshness(data([{ ...entry('one', 'BTC', 'missing'), fetched_at: 0 }]), 'BTC').state).toBe('unknown')
  })

  it('preserves valid counts while separately flagging cache degradation', () => {
    const input = data([entry('one', 'BTC', 'fresh')])
    input.cache_backend.degraded = true
    expect(summarizeSourceFreshness(input, 'BTC')).toMatchObject({ state: 'ready', fresh: 1, degraded: true })
    input.cache_backend.degraded = false
    input.cache_backend.connected = false
    expect(summarizeSourceFreshness(input, 'BTC')).toMatchObject({ state: 'ready', fresh: 1, degraded: true })
  })
})
