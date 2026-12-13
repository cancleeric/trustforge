// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { BridgeHologramProvider } from '../components/BridgeHologramContext'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import StatusPage from './StatusPage'

vi.mock('../lib/endpoints', async importOriginal => ({
  ...await importOriginal<typeof import('../lib/endpoints')>(),
  getStatus: vi.fn().mockResolvedValue({ ok: true, data: {
    version: 'status-test', uptime_seconds: 12, bedrock_capable: false,
    cache_backend: { name: 'memory', active_backend: 'memory', degraded: false },
    freshness: { fresh: 1, stale: 0, missing: 0, entries: [] },
  } }),
  getCosts: vi.fn().mockResolvedValue({ ok: true, data: { total_cost_usd: 0, run_count: 0 } }),
}))
const setData = vi.fn()
function mount() {
  return render(<MemoryRouter><HermesI18nProvider><BridgeHologramProvider value={{ data: null, setData }}><StatusPage /></BridgeHologramProvider></HermesI18nProvider></MemoryRouter>)
}
function openLearning() {
  const summary = screen.getByText('系統學習資訊')
  const details = summary.closest('details')!
  details.open = true
  fireEvent(details, new Event('toggle'))
  return details
}
beforeEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; path=/' })
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('WP05 existing Status destination learning disclosure', () => {
  it('loads status and costs independently while training stays unmounted until expanded and may stay pending', async () => {
    const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>(() => new Promise<Response>(() => {}))
    vi.stubGlobal('fetch', fetchMock)
    mount()
    expect(screen.getByText('系統學習資訊').closest('details')).not.toHaveAttribute('open')
    expect(fetchMock).not.toHaveBeenCalled()
    expect(await screen.findByText('status-test')).toBeInTheDocument()
    expect(screen.getByText('成本摘要')).toBeInTheDocument()
    const details = openLearning()
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    expect(fetchMock.mock.calls[0][0]).toBe('/api/training-status')
    expect(screen.getByText('status-test')).toBeInTheDocument()
    expect(screen.getByText('成本摘要')).toBeInTheDocument()
    expect(screen.getByText('載入中…')).toBeInTheDocument()
    details.open = false
    fireEvent(details, new Event('toggle'))
    expect(screen.queryByText('載入中…')).toBeNull()
  })
  it('uses the unchanged public card and its neutral 404 semantics in the destination', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({ ok: false }) }))
    mount()
    openLearning()
    expect(await screen.findByText('訓練資料未啟用')).toHaveAttribute('data-training-status-diagnostic', 'HTTP 404')
    expect(screen.getByLabelText('Status: 中性')).toBeInTheDocument()
    expect(screen.queryByText(/HTTP 404|信任成功率/)).toBeNull()
    await act(async () => { await Promise.resolve() })
    expect(screen.getByText('status-test')).toBeInTheDocument()
  })
})
