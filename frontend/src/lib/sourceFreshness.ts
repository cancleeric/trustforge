import type { StatusData } from './types'

export interface SourceFreshnessReading {
  data: StatusData | null
  receivedAt: number | null
  checking: boolean
  failed: boolean
}

export type CoinSourceFreshness =
  | { state: 'unknown'; coin: string; reason: 'unavailable' | 'untracked' | 'invalid' }
  | { state: 'ready'; coin: string; fresh: number; stale: number; missing: number; total: number; degraded: boolean }

/** Counts TTL-tracked source/coin cells, never providers or a report's scan count. */
export function summarizeSourceFreshness(data: StatusData | null, coin: string): CoinSourceFreshness {
  const symbol = coin.trim().toUpperCase()
  const unknown = (reason: 'unavailable' | 'untracked' | 'invalid'): CoinSourceFreshness =>
    ({ state: 'unknown', coin: symbol, reason })
  if (!data) return unknown('unavailable')
  if (!symbol || !Array.isArray(data.freshness?.entries) || !data.cache_backend ||
      typeof data.cache_backend.degraded !== 'boolean' || typeof data.cache_backend.connected !== 'boolean') return unknown('invalid')

  let fresh = 0
  let stale = 0
  let missing = 0
  const sources = new Set<string>()
  const finiteNonnegative = (value: unknown): value is number =>
    typeof value === 'number' && Number.isFinite(value) && value >= 0
  for (const entry of data.freshness.entries) {
    if (!entry || typeof entry.coin !== 'string') return unknown('invalid')
    if (entry.coin.trim().toUpperCase() !== symbol) continue
    if (typeof entry.source !== 'string' || !entry.source.trim() || entry.source !== entry.source.trim() ||
        sources.has(entry.source)) return unknown('invalid')
    sources.add(entry.source)
    if (entry.status === 'missing') {
      if (entry.fetched_at !== null || entry.age_seconds !== null) return unknown('invalid')
      missing += 1
    } else if (entry.status === 'fresh' || entry.status === 'stale') {
      if (!finiteNonnegative(entry.fetched_at) || !finiteNonnegative(entry.age_seconds)) return unknown('invalid')
      if (entry.status === 'fresh') fresh += 1
      else stale += 1
    } else return unknown('invalid')
  }
  if (!sources.size) return unknown('untracked')
  return {
    state: 'ready', coin: symbol, fresh, stale, missing, total: sources.size,
    degraded: data.cache_backend.degraded || !data.cache_backend.connected,
  }
}
