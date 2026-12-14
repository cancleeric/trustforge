// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider, useHermesI18n } from '../hermes/hermesI18n'
import type { FreshnessEntry, StatusData } from '../lib/types'
import HermesDashboard from './HermesDashboard'

vi.mock('../lib/endpoints', () => ({
  getOverview: vi.fn().mockResolvedValue({ ok: false, error: { code: 'offline', message: 'offline' } }),
  getCosts: vi.fn().mockResolvedValue({ ok: true, data: { total_cost_usd: 0 } }),
  getHealth: vi.fn().mockResolvedValue({ ok: true, data: { version: 'test' } }),
  getAnalysisFlow: vi.fn().mockResolvedValue({ ok: true, data: { stages: [] } }),
  getAnalysisJourney: vi.fn().mockResolvedValue({ ok: true, data: { jobs: [], dead_letters: [] } }),
  getAnalysisQuestionContext: vi.fn().mockResolvedValue({ ok: true, data: { matches: [], conversation: [] } }),
  getHermesUpgrades: vi.fn().mockResolvedValue({ ok: false, error: { code: 'offline', message: 'offline' } }),
  getWhaleSummary: vi.fn().mockResolvedValue({ ok: true, data: null }),
}))
vi.mock('../hermes/HermesTopBar', () => ({ default: ({ serviceMonitor }: { serviceMonitor: Record<string, string> }) => <output data-testid="source-monitor">{serviceMonitor.sources}</output> }))
vi.mock('../hermes/HermesLeftRail', () => ({ default: ({ onModuleSelect }: { onModuleSelect: (id: string) => void }) => <button onClick={() => onModuleSelect('history')}>Open history</button> }))
vi.mock('../hermes/CurrencyGalaxy', () => ({ default: ({ onSelect }: { onSelect: (id: string) => void }) => <><button onClick={() => onSelect('btc')}>Focus BTC</button><button onClick={() => onSelect('eth')}>Focus ETH</button></> }))
vi.mock('../hermes/HermesRightRail', () => ({ default: () => <div data-testid="right-rail" /> }))
vi.mock('../hermes/HermesHeroTagline', () => ({ default: () => null }))
vi.mock('../hermes/StageBar', () => ({ default: () => null }))
vi.mock('../hermes/StageDrilldown', () => ({ default: () => null }))
vi.mock('../hermes/WorkspaceStageDrilldown', () => ({ default: () => null }))
vi.mock('../hermes/HermesModuleDeck', () => ({ default: () => null }))
vi.mock('../hermes/HermesUpgradeShip', () => ({ default: () => null }))
vi.mock('../hermes/HermesOnboarding', () => ({ default: () => null }))
vi.mock('../components/HermesBeginnerNarrative', () => ({ default: () => null }))
vi.mock('../hermes/HermesMobileDivergenceEntry', () => ({ default: () => null }))
vi.mock('../components/TrainingStatusCard', () => ({ default: () => null }))
vi.mock('../components/AgentCoreStatusBadge', () => ({ default: () => null }))
vi.mock('../hermes/HermesFirstRun', () => ({ default: () => null }))
vi.mock('../components/DiandianOnboarding', () => ({ default: () => null }))
vi.mock('../components/ByokPanel', () => ({ ByokDialog: () => null }))
vi.mock('../hermes/FpsMeter', () => ({ default: () => null }))
vi.mock('../lib/useReducedMotion', () => ({ useReducedMotion: () => ({ reducedMotion: true, toggle: () => {} }) }))
vi.mock('../hermes/useAdaptiveQuality', () => ({ useAdaptiveQuality: () => ({ fps: 60, quality: 'high', measuring: false }) }))

const now = Date.parse('2026-12-14T02:00:00Z')
const row = (source: string, coin: string, status: FreshnessEntry['status']): FreshnessEntry => ({ source, coin, status, fetched_at: status === 'missing' ? null : 1_700_000_000, age_seconds: status === 'missing' ? null : 60 })
const statusData = (entries: FreshnessEntry[]): StatusData => ({
  version: 'test', uptime_seconds: 1, bedrock_capable: false, live_token_set: false,
  cache_backend: { name: 'test', connected: true, primary_connected: true, active_backend: 'test', degraded: false },
  freshness: {
    fresh: entries.filter(row => row.status === 'fresh').length,
    stale: entries.filter(row => row.status === 'stale').length,
    missing: entries.filter(row => row.status === 'missing').length,
    entries,
  },
})
const reply = (data: unknown, status = 200): Response => ({ ok: status < 400, status, json: async () => ({ ok: true, data }) } as Response)
const historyReply = () => reply({ history: [] })
const cells = () => screen.getByRole('region', { name: 'BTC 來源快照' })
function Controls() {
  const { setLocale } = useHermesI18n()
  return <><output aria-label="location">{useLocation().search}</output><button onClick={() => setLocale('en')}>English</button></>
}
function mount() {
  return render(<MemoryRouter initialEntries={['/?qa=1&coin=BTC&type=multi_source&q=Question&mode=sentiment']}><HermesI18nProvider><HermesDashboard /><Controls /></HermesI18nProvider></MemoryRouter>)
}
async function settle() { await act(async () => { await Promise.resolve() }) }

describe('homepage source snapshot polling', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(now)
    document.cookie = 'diandian_onboarding_done=1; path=/'
    document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() })))
    vi.stubGlobal('ResizeObserver', undefined)
  })
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it('uses one existing poll for all coins and keeps the summary mounted without the mobile right rail', async () => {
    const payload = statusData([row('one', 'BTC', 'fresh'), row('two', 'BTC', 'missing'), row('one', 'ETH', 'stale'), row('two', 'ETH', 'missing')])
    const fetcher = vi.fn(async (url: string) => url === '/api/status' ? reply(payload) : historyReply())
    vi.stubGlobal('fetch', fetcher)
    mount()
    await settle()
    expect(cells()).toHaveTextContent('新鮮1過期0缺席1')
    expect(screen.queryByTestId('right-rail')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Focus ETH' }))
    expect(screen.getByRole('region', { name: 'ETH 來源快照' })).toHaveTextContent('新鮮0過期1缺席1')
    const location = new URLSearchParams(screen.getByLabelText('location').textContent ?? '')
    expect([location.get('coin'), location.get('type'), location.get('q'), location.get('mode')]).toEqual(['ETH', 'multi_source', 'Question', 'sentiment'])
    expect(fetcher.mock.calls.filter(([url]) => url === '/api/status')).toHaveLength(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(fetcher.mock.calls.filter(([url]) => url === '/api/status')).toHaveLength(2)
  })

  it('keeps a last-good result on failure, labels it old, and recovers on a later successful check', async () => {
    let checks = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url !== '/api/status') return historyReply()
      checks += 1
      return checks === 2 ? reply(statusData([]), 502) : reply(statusData([row('one', 'BTC', checks === 1 ? 'fresh' : 'stale')]))
    }))
    mount()
    await settle()
    expect(cells()).toHaveTextContent('新鮮1過期0缺席0')
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(cells()).toHaveTextContent('新鮮1過期0缺席0')
    expect(cells().querySelector('time')).toHaveAttribute('datetime', new Date(now).toISOString())
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('error')
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(within(cells()).queryByRole('status')).toBeNull()
    expect(cells()).toHaveTextContent('新鮮0過期1缺席0')
    expect(cells().querySelector('time')).toHaveAttribute('datetime', new Date(now + 20_000).toISOString())
  })

  it.each([429, 502])('does not show zeros when HTTP %s falsely carries a successful status body', async code => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url === '/api/status' ? reply(statusData([]), code) : historyReply()))
    mount()
    await settle()
    expect(cells().querySelector('dl')).toBeNull()
    expect(within(cells()).getByRole('status')).toHaveTextContent('暫時無法使用')
    expect(cells().querySelector('time')).toBeNull()
  })

  it('keeps a good snapshot when a later success envelope has an invalid status contract', async () => {
    let checks = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url !== '/api/status' ? historyReply()
      : reply(++checks === 1 ? statusData([row('one', 'BTC', 'fresh')]) : { freshness: { fresh: 0, stale: 0, missing: 0 } })))
    mount()
    await settle()
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(cells()).toHaveTextContent('新鮮1過期0缺席0')
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(cells().querySelector('time')).toHaveAttribute('datetime', new Date(now).toISOString())
  })

  it.each(['immediate', 'deferred'] as const)('exposes continuous idle timeouts with %s abort completion until a real success', async completion => {
    let checks = 0
    let recover = false
    const rejections: Array<() => void> = []
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      if (url !== '/api/status') return Promise.resolve(historyReply())
      if (++checks === 1 || recover) return Promise.resolve(reply(statusData([row('one', 'BTC', recover ? 'stale' : 'fresh')])))
      return new Promise<Response>((_resolve, reject) => {
        init!.signal!.addEventListener('abort', () => {
          const finish = () => reject(new DOMException('Aborted', 'AbortError'))
          if (completion === 'deferred') rejections.push(finish)
          else finish()
        }, { once: true })
      })
    }))
    mount()
    await settle()
    expect(cells()).toHaveTextContent('新鮮1過期0缺席0')
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(checks).toBe(3)
    if (completion === 'deferred') await act(async () => { rejections.shift()!(); await Promise.resolve() })
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('error')
    expect(cells()).toHaveTextContent('檢查中')
    expect(cells().querySelector('time')).toHaveAttribute('datetime', new Date(now).toISOString())
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    if (completion === 'deferred') await act(async () => { rejections.shift()!(); await Promise.resolve() })
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('error')
    recover = true
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    if (completion === 'deferred') await act(async () => { rejections.shift()!(); await Promise.resolve() })
    expect(within(cells()).queryByRole('status')).toBeNull()
    expect(cells()).toHaveTextContent('新鮮0過期1缺席0')
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('stale')
    expect(cells().querySelector('time')).toHaveAttribute('datetime', new Date(now + 40_000).toISOString())
  })

  it('still shows a module timeout before its next 30-second poll', async () => {
    let checks = 0
    vi.stubGlobal('fetch', vi.fn((url: string, init?: RequestInit) => {
      if (url !== '/api/status') return Promise.resolve(historyReply())
      if (++checks === 1) return Promise.resolve(reply(statusData([row('one', 'BTC', 'fresh')])))
      return new Promise<Response>((_resolve, reject) => init!.signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
    }))
    mount()
    await settle()
    fireEvent.click(screen.getByRole('button', { name: 'Open history' }))
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(checks).toBe(2)
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    expect(cells()).not.toHaveTextContent('檢查中')
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('error')
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(checks).toBe(3)
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
  })

  it('publishes status success and failure while history remains pending', async () => {
    let checks = 0
    vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/status'
      ? Promise.resolve(++checks === 2 ? reply(statusData([]), 502) : reply(statusData([row('one', 'BTC', checks === 1 ? 'fresh' : 'stale')])))
      : new Promise<Response>(() => {})))
    mount()
    await settle()
    expect(cells()).toHaveTextContent('新鮮1過期0缺席0')
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(within(cells()).getByRole('status')).toHaveTextContent('顯示上次成功結果')
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(within(cells()).queryByRole('status')).toBeNull()
    expect(cells()).toHaveTextContent('新鮮0過期1缺席0')
  })

  it('ignores a late old response even when the transport does not honor abort', async () => {
    const resolvers: Array<(response: Response) => void> = []
    vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/status'
      ? new Promise<Response>(resolve => { resolvers.push(resolve) }) : Promise.resolve(historyReply())))
    mount()
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(resolvers).toHaveLength(2)
    await act(async () => { resolvers[1](reply(statusData([row('one', 'BTC', 'missing')]))); await Promise.resolve() })
    expect(cells()).toHaveTextContent('新鮮0過期0缺席1')
    await act(async () => { resolvers[0](reply(statusData([row('one', 'BTC', 'fresh'), row('two', 'BTC', 'fresh')]))); await Promise.resolve() })
    expect(cells()).toHaveTextContent('新鮮0過期0缺席1')
    expect(screen.getByTestId('source-monitor')).toHaveTextContent('empty')
  })

  it('aborts replaced-effect and unmounted requests without publishing their late response or restarting polls', async () => {
    const pending: Array<{ signal: AbortSignal; resolve: (response: Response) => void }> = []
    const fetcher = vi.fn((url: string, init?: RequestInit) => url === '/api/status'
      ? new Promise<Response>(resolve => { pending.push({ signal: init!.signal as AbortSignal, resolve }) }) : Promise.resolve(historyReply()))
    vi.stubGlobal('fetch', fetcher)
    const view = mount()
    fireEvent.click(screen.getByRole('button', { name: 'Open history' }))
    expect(pending).toHaveLength(2)
    expect(pending[0].signal.aborted).toBe(true)
    await act(async () => { pending[1].resolve(reply(statusData([row('one', 'BTC', 'missing')]))); pending[0].resolve(reply(statusData([row('one', 'BTC', 'fresh')]))); await Promise.resolve() })
    expect(cells()).toHaveTextContent('新鮮0過期0缺席1')
    view.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(fetcher.mock.calls.filter(([url]) => url === '/api/status')).toHaveLength(2)
  })

  it('reserves measured height, ignores invalid/no-change sizes and disconnects its observer', async () => {
    let height = 64
    const originalRect = Element.prototype.getBoundingClientRect
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      return this.classList.contains('hermes-source-health-strip') ? new DOMRect(0, 0, 390, height) : originalRect.call(this)
    })
    const observers: Array<{ callback: ResizeObserverCallback; disconnect: ReturnType<typeof vi.fn> }> = []
    class Observer {
      callback: ResizeObserverCallback
      disconnect = vi.fn()
      observe = vi.fn()
      unobserve = vi.fn()
      constructor(callback: ResizeObserverCallback) { this.callback = callback; observers.push(this) }
    }
    vi.stubGlobal('ResizeObserver', Observer)
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url === '/api/status' ? reply(statusData([])) : historyReply()))
    const view = mount()
    await settle()
    const frame = view.container.querySelector<HTMLElement>('.hermes-frame')!
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('64px')
    const observer = observers.at(-1)!
    const callback = () => observer.callback([], observer as unknown as ResizeObserver)
    height = 96
    act(callback)
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('96px')
    const count = observers.length
    act(callback)
    expect(observers).toHaveLength(count)
    height = Number.NaN
    act(callback)
    height = -5
    act(callback)
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('96px')
    view.unmount()
    expect(observers.every(observer => observer.disconnect.mock.calls.length === 1)).toBe(true)
  })

  it('remeasures on resize and locale changes when ResizeObserver is unavailable', async () => {
    let height = 50
    const originalRect = Element.prototype.getBoundingClientRect
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      return this.classList.contains('hermes-source-health-strip') ? new DOMRect(0, 0, 390, height) : originalRect.call(this)
    })
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url === '/api/status' ? reply(statusData([])) : historyReply()))
    const view = mount()
    await settle()
    const frame = view.container.querySelector<HTMLElement>('.hermes-frame')!
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('50px')
    height = 80
    fireEvent.click(screen.getByRole('button', { name: 'English' }))
    expect(screen.getByRole('region', { name: 'BTC source snapshots' })).toBeInTheDocument()
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('80px')
    height = 90
    fireEvent.click(screen.getByRole('button', { name: 'Focus ETH' }))
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('90px')
    height = 100
    fireEvent(window, new Event('resize'))
    expect(frame.style.getPropertyValue('--hermes-source-health-height')).toBe('100px')
  })
})
