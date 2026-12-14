// @vitest-environment jsdom
import { act, fireEvent, render, screen } from '@testing-library/react'
import { StrictMode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider, useHermesI18n } from '../hermes/hermesI18n'
import type { AdminConfigData } from '../lib/types'
import AdminPage from './AdminPage'

const config: AdminConfigData = {
  daily_cap_usd: { config: null, env: '0', default: 3, effective: 0, source: 'env' },
  bedrock_enabled: { config: false, bedrock_model_id_set: false, effective: false, source: 'config' },
  multi_angle_narration_enabled: { config: null, env: null, default: true, effective: false, source: 'global_gate_blocked' },
  hermes_autonomy_enabled: { config: false, env: null, effective: false, source: 'config' },
  live_token: { config_configured: false, config_last4: null, env_configured: false, effective_configured: false, source: 'none' },
  version: null, updated_at: null, updated_by: null, exists: false, version_corrupt: false,
}

function jsonResponse(status: number, body: unknown) {
  return { status, json: () => Promise.resolve(body) } as Response
}

function mockFetch(configResponse: (init?: RequestInit) => Promise<Response>) {
  const fetchMock = vi.fn((url: string, init?: RequestInit) => {
    if (url === '/api/admin/config') return configResponse(init)
    if (url === '/api/admin/audit') return Promise.resolve(jsonResponse(200, { ok: true, data: { records: [], limit: 50 } }))
    if (url === '/api/admin/backend-providers') return Promise.resolve(jsonResponse(200, { ok: true, data: {
      kind: 'backend_provider_registry', providers: {}, valid_providers: [], provider_keys: [], hot_config: true, restart_required: false,
    } }))
    return Promise.resolve(jsonResponse(200, { ok: true, data: { configured: false, source: 'unconfigured', last_verified_at: null } }))
  })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function LocaleButton() {
  const { setLocale } = useHermesI18n()
  return <button onClick={() => setLocale('en')}>English fixture</button>
}

function mount() {
  return render(<HermesI18nProvider><LocaleButton /><AdminPage /></HermesI18nProvider>)
}

function submit(value: string) {
  fireEvent.change(screen.getByLabelText('管理 token'), { target: { value } })
  fireEvent.click(screen.getByRole('button', { name: '進入管理面' }))
}

describe('WP08 admin token gate with real API client and fixture fetch only', () => {
  beforeEach(() => {
    sessionStorage.clear()
    document.cookie = 'trustforge_hermes_locale=; Max-Age=0'
  })
  afterEach(() => vi.unstubAllGlobals())

  it('starts masked; native non-submit toggle preserves the input without authentication', () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonResponse(401, { ok: false, error: { code: 'unauthorized', message: 'fixture only' } })))
    mount()
    const input = screen.getByLabelText('管理 token')
    fireEvent.change(input, { target: { value: 'fixture-visible-only' } })
    expect(input).toHaveAttribute('type', 'password')
    expect(input).toHaveAttribute('autocomplete', 'new-password')
    const show = screen.getByRole('button', { name: '顯示 Admin Token' })
    expect(show).toHaveAttribute('type', 'button')
    expect(show).toHaveAttribute('aria-pressed', 'false')
    expect(show).toHaveAttribute('aria-controls', input.id)
    show.focus()
    fireEvent.click(show)
    expect(input).toHaveAttribute('type', 'text')
    expect(input).toHaveValue('fixture-visible-only')
    expect(screen.getByRole('button', { name: '隱藏 Admin Token', pressed: true })).toHaveFocus()
    fireEvent.click(screen.getByRole('button', { name: '隱藏 Admin Token' }))
    expect(input).toHaveAttribute('type', 'password')
    expect(fetchMock).not.toHaveBeenCalled()
    expect(sessionStorage.getItem('tf-admin-token')).toBeNull()
  })

  it.each(['blur', 'pagehide', 'visibilitychange'])('masks when leaving through %s', (eventName) => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonResponse(200, { ok: true, data: config })))
    mount()
    fireEvent.click(screen.getByRole('button', { name: '顯示 Admin Token' }))
    expect(screen.getByLabelText('管理 token')).toHaveAttribute('type', 'text')
    fireEvent(eventName === 'visibilitychange' ? document : window, new Event(eventName))
    expect(screen.getByLabelText('管理 token')).toHaveAttribute('type', 'password')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('shows an associated empty-value prompt for form submission without a request', () => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonResponse(200, { ok: true, data: config })))
    mount()
    const input = screen.getByLabelText('管理 token')
    fireEvent.change(input, { target: { value: '   ' } })
    fireEvent.submit(input.closest('form')!)
    expect(screen.getByRole('alert')).toHaveTextContent('請輸入管理 token')
    expect(input).toHaveAttribute('aria-invalid', 'true')
    expect(input).toHaveAttribute('aria-describedby', screen.getByRole('alert').id)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it.each(['123456', 'fixture.opaque-A_B+/:= token'])('retains the existing token contract for fixture %s and masks after lock', async (fixtureToken) => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonResponse(200, { ok: true, data: config })))
    mount()
    fireEvent.click(screen.getByRole('button', { name: '顯示 Admin Token' }))
    submit(fixtureToken)
    const lock = await screen.findByRole('button', { name: '鎖定並清除 token' })
    expect(fetchMock.mock.calls.filter(([url]) => url === '/api/admin/config')).toHaveLength(1)
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/admin/config')
    expect(init.headers).toMatchObject({ 'X-Admin-Token': fixtureToken })
    expect(init.cache).toBe('no-store')
    expect(sessionStorage.getItem('tf-admin-token')).toBe(fixtureToken)
    fireEvent.click(lock)
    expect(screen.getByLabelText('管理 token')).toHaveAttribute('type', 'password')
    expect(screen.getByLabelText('管理 token')).toHaveValue('')
    expect(sessionStorage.getItem('tf-admin-token')).toBeNull()
  })

  it.each([
    [401, 'unauthorized', '認證未通過', 'Authentication failed'],
    [404, 'not_found', '管理入口不可用', 'admin entry is unavailable'],
    [429, 'rate_limited', '嘗試次數過多', 'Too many attempts'],
    [502, 'upstream_error', '服務或網路暫時無法使用', 'service or network is temporarily unavailable'],
  ])('localizes HTTP %s code %s without raw details or automatic retry', async (status, code, zh, en) => {
    const fetchMock = mockFetch(() => Promise.resolve(jsonResponse(Number(status), { ok: false, error: { code, message: 'FIXTURE RAW BACKEND DETAIL NOT FOR DISPLAY' } })))
    mount()
    submit('fixture-rejected-token')
    expect(await screen.findByRole('alert')).toHaveTextContent(zh)
    expect(screen.getByLabelText('管理 token')).toHaveAttribute('type', 'password')
    expect(screen.queryByText(/FIXTURE RAW BACKEND DETAIL/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /重新嘗試|Retry/ })).not.toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(sessionStorage.getItem('tf-admin-token')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'English fixture' }))
    expect(screen.getByRole('alert')).toHaveTextContent(en)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('uses a neutral deployment hint for the actual HTML-404-to-parse_error client path', async () => {
    const fetchMock = mockFetch(() => Promise.resolve({ status: 404, json: () => Promise.reject(new SyntaxError('fixture HTML 404')) } as Response))
    mount()
    submit('fixture-entry-token')
    expect(await screen.findByRole('alert')).toHaveTextContent('管理入口不可用或回應格式不符，請確認網址與部署版本。')
    expect(screen.getByRole('alert')).not.toHaveTextContent(/未啟用|not enabled|fixture HTML/)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('distinguishes a network failure without retrying or showing thrown details', async () => {
    const fetchMock = mockFetch(() => Promise.reject(new Error('fixture-private-network-detail')))
    mount()
    submit('fixture-network-token')
    expect(await screen.findByRole('alert')).toHaveTextContent('服務或網路暫時無法使用')
    expect(screen.getByRole('alert')).not.toHaveTextContent('fixture-private-network-detail')
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('distinguishes the real API timeout and permits only an explicit retry', async () => {
    vi.useFakeTimers()
    const fetchMock = mockFetch((init) => new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('fixture abort', 'AbortError')))
    }))
    try {
      mount()
      submit('fixture-timeout-token')
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
      expect(screen.getByRole('alert')).toHaveTextContent('驗證請求逾時')
      expect(fetchMock).toHaveBeenCalledTimes(1)
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
      expect(fetchMock).toHaveBeenCalledTimes(1)
      fireEvent.click(screen.getByRole('button', { name: '進入管理面' }))
      expect(fetchMock).toHaveBeenCalledTimes(2)
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    } finally {
      vi.useRealTimers()
    }
  })

  it('resets visibility and unsaved input on unmount and remount', () => {
    mockFetch(() => Promise.resolve(jsonResponse(200, { ok: true, data: config })))
    const first = mount()
    fireEvent.change(screen.getByLabelText('管理 token'), { target: { value: 'fixture-unsaved-token' } })
    fireEvent.click(screen.getByRole('button', { name: '顯示 Admin Token' }))
    first.unmount()
    mount()
    expect(screen.getByLabelText('管理 token')).toHaveAttribute('type', 'password')
    expect(screen.getByLabelText('管理 token')).toHaveValue('')
  })
  it('StrictMode retries an aborted stored-session validation and finishes the surviving read', async () => {
    // Node 25 may expose a non-Storage WebStorage placeholder in this unit
    // environment. Observe every attempted persistent write explicitly; the
    // browser E2E separately verifies native localStorage contents.
    const persistentWrite = vi.fn()
    vi.stubGlobal('localStorage', { getItem: () => null, setItem: persistentWrite })
    sessionStorage.setItem('tf-admin-token', 'synthetic-stored-session')
    const signals: AbortSignal[] = []
    const fetchMock = mockFetch(init => {
      signals.push(init!.signal as AbortSignal)
      return Promise.resolve(jsonResponse(200, { ok: true, data: config }))
    })
    render(<StrictMode><HermesI18nProvider><AdminPage /></HermesI18nProvider></StrictMode>)
    expect(await screen.findByRole('button', { name: '鎖定並清除 token' })).toBeVisible()
    expect(signals).toHaveLength(2)
    expect(signals[0].aborted).toBe(true)
    expect(signals[1].aborted).toBe(false)
    expect(fetchMock.mock.calls.filter(([url]) => url === '/api/admin/config')).toHaveLength(2)
    expect(fetchMock.mock.calls.every(([, init]) => !init?.method || init.method === 'GET')).toBe(true)
    expect(sessionStorage.getItem('tf-admin-token')).toBe('synthetic-stored-session')
    expect(persistentWrite).not.toHaveBeenCalled()
  })

  it('ignores a late rejected read from the aborted StrictMode setup after a surviving success', async () => {
    sessionStorage.setItem('tf-admin-token', 'synthetic-stored-session')
    let releaseFirst!: (value: Response) => void
    const first = new Promise<Response>(resolve => { releaseFirst = resolve })
    let reads = 0
    mockFetch(() => ++reads === 1 ? first : Promise.resolve(jsonResponse(200, { ok: true, data: config })))
    render(<StrictMode><HermesI18nProvider><AdminPage /></HermesI18nProvider></StrictMode>)
    expect(await screen.findByRole('button', { name: '鎖定並清除 token' })).toBeVisible()
    await act(async () => { releaseFirst(jsonResponse(401, { ok: false, error: { code: 'unauthorized', message: 'stale fixture' } })); await first })
    expect(screen.getByRole('button', { name: '鎖定並清除 token' })).toBeVisible()
    expect(sessionStorage.getItem('tf-admin-token')).toBe('synthetic-stored-session')
  })

})
