// @vitest-environment jsdom
import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import SourceFreshnessSummary from './SourceFreshnessSummary'
import type { CoinSourceFreshness, SourceFreshnessReading } from '../lib/sourceFreshness'

const ready: CoinSourceFreshness = { state: 'ready', coin: 'BTC', fresh: 2, stale: 1, missing: 3, total: 6, degraded: false }
const checkedAt = Date.parse('2026-12-14T02:00:00Z')
const reading: SourceFreshnessReading = {
  data: {
    version: 'test', uptime_seconds: 1, bedrock_capable: false, live_token_set: false,
    cache_backend: { name: 'test', connected: true, primary_connected: true, active_backend: 'test', degraded: false },
    freshness: { fresh: 2, stale: 1, missing: 3, entries: [] },
  },
  receivedAt: checkedAt, checking: false, failed: false,
}

describe('SourceFreshnessSummary', () => {
  it('shows scoped cell counts and labels the receipt time as a successful check', () => {
    render(<SourceFreshnessSummary summary={ready} reading={reading} locale="zh-TW" />)
    const region = screen.getByRole('region', { name: 'BTC 來源快照' })
    expect(region).toHaveTextContent('BTC · 來源快照格')
    expect(region).toHaveTextContent('新鮮2過期1缺席3')
    expect(region).toHaveTextContent('非供應商／當次掃描量')
    expect(region).toHaveTextContent('最近成功檢查')
    expect(region.querySelector('time')).toHaveAttribute('datetime', '2026-12-14T02:00:00.000Z')
    expect(region).not.toHaveTextContent('來源更新')
  })

  it('retains old counts and the old check time while clearly exposing a failed refresh', () => {
    render(<SourceFreshnessSummary summary={ready} reading={{ ...reading, failed: true }} locale="zh-TW" />)
    const region = screen.getByRole('region', { name: 'BTC 來源快照' })
    expect(within(region).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(region).toHaveTextContent('新鮮2過期1缺席3')
    expect(region.querySelector('time')).toHaveAttribute('datetime', '2026-12-14T02:00:00.000Z')
  })

  it('does not turn an unavailable response into three healthy zeros', () => {
    render(<SourceFreshnessSummary summary={{ state: 'unknown', coin: 'ETH', reason: 'unavailable' }} reading={{ data: null, receivedAt: null, checking: false, failed: true }} locale="en" />)
    const region = screen.getByRole('region', { name: 'ETH source snapshots' })
    expect(region.querySelector('dl')).toBeNull()
    expect(region.querySelector('time')).toBeNull()
    expect(within(region).getByRole('status')).toHaveTextContent('unavailable')
    expect(region).not.toHaveTextContent('0')
  })

  it('explains an all-missing snapshot matrix without declaring provider failures', () => {
    render(<SourceFreshnessSummary summary={{ ...ready, fresh: 0, stale: 0, missing: 6 }} reading={reading} locale="en" />)
    const region = screen.getByRole('region', { name: 'BTC source snapshots' })
    expect(region).toHaveTextContent('Fresh0Stale0Missing6')
    expect(region).toHaveTextContent('missing cells do not mean provider failures')
  })

  it('distinguishes cache degradation from the cell freshness values', () => {
    render(<SourceFreshnessSummary summary={{ ...ready, degraded: true }} reading={reading} locale="zh-TW" />)
    expect(screen.getByRole('region', { name: 'BTC 來源快照' })).toHaveTextContent('新鮮2過期1缺席3')
    expect(screen.getByText(/快取讀取降級/)).toBeInTheDocument()
  })

  it('switches language without changing counts and rejects invalid check timestamps', () => {
    const { rerender } = render(<SourceFreshnessSummary summary={ready} reading={reading} locale="zh-TW" />)
    rerender(<SourceFreshnessSummary summary={ready} reading={{ ...reading, receivedAt: Number.POSITIVE_INFINITY }} locale="en" />)
    const region = screen.getByRole('region', { name: 'BTC source snapshots' })
    expect(region).toHaveTextContent('Fresh2Stale1Missing3')
    expect(region).toHaveTextContent('Last successful check: None')
    expect(region.querySelector('time')).toBeNull()
    expect(region).not.toHaveTextContent('Invalid Date')
  })
})
