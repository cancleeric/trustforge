// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import ByokPanel from './ByokPanel'
import { BYOK_PROVIDERS } from '../lib/byok'

const KEY = 'synthetic-canary-credential-1234567890'
const metadata = { enabled: true, providers: BYOK_PROVIDERS, reason: 'enabled' }
const catalog = { models: [{ id: 'fresh-model', label: 'fresh-model' }], model_access: 'not_tested' }
const calls: Array<{ path: string; options: RequestInit }> = []
let fetcher: ReturnType<typeof vi.fn>
beforeEach(() => {
  document.cookie = 'trustforge_hermes_locale=en; Path=/'
  calls.length = 0
  fetcher = vi.fn(async (path: string, options: RequestInit) => {
    calls.push({ path, options })
    const data = path.endsWith('/providers') ? metadata : path.endsWith('/narrative') ? {
      text: '<script>untrusted output</script>', provider: 'deepseek', requested_model: 'fresh-model', returned_model: 'fresh-model',
      usage: null, usage_status: 'unknown', context_origin: 'general_question',
    } : catalog
    return { ok: true, json: async () => ({ data }) }
  })
  vi.stubGlobal('fetch', fetcher)
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals() })

async function ready() {
  await screen.findByLabelText('Provider')
  fireEvent.change(screen.getByLabelText('API key (page memory only)'), { target: { value: KEY } })
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  await screen.findByRole('option', { name: 'fresh-model' })
  fireEvent.change(screen.getByLabelText('Model'), { target: { value: 'fresh-model' } })
}

test('three provider contract, explicit metadata and paid consent, plaintext result and zero storage', async () => {
  const storage = vi.spyOn(Storage.prototype, 'setItem')
  render(<ByokPanel />)
  await ready()
  expect(screen.getByText(/Use your own key and pay your provider for independent interpretation only/)).toHaveTextContent('Formal analysis and trust scores stay unchanged.')
  expect([...screen.getByLabelText<HTMLSelectElement>('Provider').options].map(o => o.value)).toEqual(['deepseek', 'openai', 'openrouter'])
  expect(screen.getByLabelText('API key (page memory only)')).toHaveAttribute('type', 'password')
  fireEvent.click(screen.getByRole('button', { name: 'Test connection (no generation)' }))
  await screen.findByText(/Connection\/key accepted/)
  expect(calls.some(c => c.path.endsWith('/narrative'))).toBe(false)
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'Explain uncertainty' } })
  expect(screen.getByRole('button', { name: 'Send one interpretation' })).toBeDisabled()
  fireEvent.click(screen.getByRole('checkbox'))
  fireEvent.click(screen.getByRole('button', { name: 'Send one interpretation' }))
  fireEvent.click(screen.getByRole('button', { name: 'Send one interpretation' }))
  await screen.findByText('<script>untrusted output</script>')
  expect(screen.getByRole('heading', { level: 3 })).toHaveTextContent('Independent LLM interpretation · formal analysis and trust scores unchanged')
  expect(document.querySelector('script')).toBeNull()
  const generated = calls.filter(c => c.path.endsWith('/narrative'))
  expect(generated).toHaveLength(1)
  expect(generated[0].options.headers).toMatchObject({ 'X-TrustForge-Provider-Key': KEY })
  expect(generated[0].options.body).not.toContain(KEY)
  expect(JSON.parse(generated[0].options.body as string)).toMatchObject({ confirm_paid: true, model: 'fresh-model' })
  expect(screen.getByText('Usage unknown')).toBeInTheDocument()
  expect(storage).not.toHaveBeenCalled()
  storage.mockRestore()
})

test('provider switching aborts late responses, A to B to A cannot restore credentials or consent', async () => {
  let resolve: (value: unknown) => void = () => {}
  render(<ByokPanel />)
  await screen.findByLabelText('Provider')
  fetcher.mockImplementationOnce((path: string, options: RequestInit) => {
    calls.push({ path, options })
    return new Promise(r => { resolve = r })
  })
  fireEvent.change(screen.getByLabelText('API key (page memory only)'), { target: { value: KEY } })
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  const signal = calls.at(-1)?.options.signal
  fireEvent.change(screen.getByLabelText('Provider'), { target: { value: 'openai' } })
  expect(signal?.aborted).toBe(true)
  resolve({ ok: true, json: async () => ({ data: catalog }) })
  await waitFor(() => expect(screen.queryByRole('option', { name: 'fresh-model' })).toBeNull())
  fireEvent.change(screen.getByLabelText('Provider'), { target: { value: 'deepseek' } })
  expect(screen.getByLabelText('API key (page memory only)')).toHaveValue('')
  expect(screen.getByRole('checkbox')).not.toBeChecked()
  expect(screen.getByRole('button', { name: 'Send one interpretation' })).toBeDisabled()
})

test('unmount aborts pending request and remount starts empty', async () => {
  const view = render(<ByokPanel />)
  await ready()
  fetcher.mockImplementationOnce((path: string, options: RequestInit) => {
    calls.push({ path, options }); return new Promise(() => {})
  })
  fireEvent.click(screen.getByRole('button', { name: 'Test connection (no generation)' }))
  const signal = calls.at(-1)?.options.signal
  view.unmount()
  expect(signal?.aborted).toBe(true)
  render(<ByokPanel />)
  await screen.findByLabelText('Provider')
  expect(screen.getByLabelText('API key (page memory only)')).toHaveValue('')
})

test('disabled policy does not request a key or pretend success', async () => {
  fetcher.mockResolvedValue({ ok: true, json: async () => ({ data: { ...metadata, enabled: false } }) })
  render(<ByokPanel />)
  await screen.findByText('User-key interpretation is currently disabled')
  expect(screen.queryByLabelText('API key (page memory only)')).toBeNull()
  expect(calls.every(c => c.path.endsWith('/providers'))).toBe(true)
})

test('edited model, key, question or page evidence revokes paid consent', async () => {
  const evidence = { coin: 'BTC', generated_at: '2026-12-13', excerpts: [{ source: 'public', claim: 'unverified' }] }
  const view = render(<ByokPanel evidence={evidence} />)
  await ready()
  const consent = screen.getByRole('checkbox', { name: /I consent/ })
  fireEvent.click(consent)
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'new question' } })
  expect(consent).not.toBeChecked()
  fireEvent.click(consent)
  fireEvent.click(screen.getByRole('checkbox', { name: /Include public/ }))
  expect(consent).not.toBeChecked()
  fireEvent.click(consent)
  view.rerender(<ByokPanel evidence={{ ...evidence, generated_at: '2026-12-14' }} />)
  expect(consent).not.toBeChecked()
  fireEvent.click(consent)
  fireEvent.change(screen.getByLabelText('API key (page memory only)'), { target: { value: KEY + 'B' } })
  expect(consent).not.toBeChecked()
})

test('safe unknown error and pagehide clear key and abort request', async () => {
  render(<ByokPanel />)
  await ready()
  fetcher.mockResolvedValueOnce({ ok: false, json: async () => ({ error: { code: KEY } }) })
  fireEvent.click(screen.getByRole('button', { name: 'Test connection (no generation)' }))
  await screen.findByText('Provider unavailable. No automatic retry.')
  expect(document.body.textContent).not.toContain(KEY)
  fireEvent(window, new Event('pagehide'))
  await screen.findByText('User-key interpretation is currently disabled')
  expect(screen.queryByLabelText('API key (page memory only)')).toBeNull()
})

test('metadata deadline leaves Working, while navigation abort never updates an unmounted panel', async () => {
  vi.useFakeTimers()
  let signal: AbortSignal | undefined
  fetcher.mockImplementation((_path: string, options: RequestInit) => {
    signal = options.signal as AbortSignal
    return new Promise((_resolve, reject) => signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))))
  })
  const view = render(<ByokPanel />)
  expect(screen.getByRole('status')).toHaveTextContent('Working…')
  await act(async () => { await vi.advanceTimersByTimeAsync(35000) })
  expect(signal?.aborted).toBe(true)
  expect(screen.getByRole('status')).toHaveTextContent('BYOK status unavailable')
  expect(screen.queryByLabelText('API key (page memory only)')).toBeNull()
  view.unmount()
  render(<ByokPanel />).unmount()
  expect(signal?.aborted).toBe(true)
  await act(async () => { await vi.advanceTimersByTimeAsync(35000) })
  expect(screen.queryByRole('status')).toBeNull()
})

test('key whitespace is rejected before browser Headers can silently trim it', async () => {
  render(<ByokPanel />)
  await screen.findByLabelText('Provider')
  fireEvent.change(screen.getByLabelText('API key (page memory only)'), { target: { value: KEY + ' ' } })
  expect(screen.getByRole('button', { name: 'Verify key and load models' })).toBeDisabled()
  expect(screen.getByRole('status')).toHaveTextContent('Check inputs and current payment consent.')
  expect(calls.every(c => c.path.endsWith('/providers'))).toBe(true)
})

test.each(['provider_unavailable', 'provider_rate_limited', 'invalid_key'])(
  'narrative consent is consumed after %s and a new manual click requires rechecking', async code => {
    render(<ByokPanel />)
    await ready()
    fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'Explain uncertainty' } })
    const consent = screen.getByRole('checkbox', { name: /I consent/ })
    const send = screen.getByRole('button', { name: 'Send one interpretation' })
    fireEvent.click(consent)
    fetcher.mockImplementationOnce(async (path: string, options: RequestInit) => {
      calls.push({ path, options })
      return { ok: false, status: 502, json: async () => ({ error: { code } }) }
    })
    await act(async () => { fireEvent.click(send) })
    expect(consent).not.toBeChecked()
    expect(send).toBeDisabled()
    fireEvent.click(send)
    await act(async () => { await Promise.resolve() })
    expect(calls.filter(c => c.path.endsWith('/narrative'))).toHaveLength(1)
    fireEvent.click(consent)
    await act(async () => { fireEvent.click(send) })
    const generated = calls.filter(c => c.path.endsWith('/narrative'))
    expect(generated).toHaveLength(2)
    expect(generated.map(c => JSON.parse(c.options.body as string).confirm_paid)).toEqual([true, true])
    expect(consent).not.toBeChecked()
  },
)

test('narrative timeout consumes consent before completion and never automatically resends', async () => {
  render(<ByokPanel />)
  await ready()
  vi.useFakeTimers()
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'Explain uncertainty' } })
  const consent = screen.getByRole('checkbox', { name: /I consent/ })
  const send = screen.getByRole('button', { name: 'Send one interpretation' })
  fireEvent.click(consent)
  fetcher.mockImplementationOnce((path: string, options: RequestInit) => {
    calls.push({ path, options })
    return new Promise((_resolve, reject) => options.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))))
  })
  fireEvent.click(send)
  const whilePending = (consent as HTMLInputElement).checked
  await act(async () => { await vi.advanceTimersByTimeAsync(35000) })
  expect(whilePending).toBe(false)
  expect(screen.getByRole('status')).toHaveTextContent('Unknown outcome; charges may apply. No automatic retry.')
  expect(consent).not.toBeChecked()
  expect(send).toBeDisabled()
  fireEvent.click(send)
  expect(calls.filter(c => c.path.endsWith('/narrative'))).toHaveLength(1)
  fireEvent.click(consent)
  await act(async () => { fireEvent.click(send) })
  expect(calls.filter(c => c.path.endsWith('/narrative'))).toHaveLength(2)
  expect(consent).not.toBeChecked()
})

test('explicit abort keeps consent consumed and requires a new manual confirmation', async () => {
  render(<ByokPanel />)
  await ready()
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'Explain uncertainty' } })
  const consent = screen.getByRole('checkbox', { name: /I consent/ })
  const send = screen.getByRole('button', { name: 'Send one interpretation' })
  fireEvent.click(consent)
  fetcher.mockImplementationOnce((path: string, options: RequestInit) => {
    calls.push({ path, options })
    return new Promise((_resolve, reject) => options.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))))
  })
  fireEvent.click(send)
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Cancel request' })) })
  expect(consent).not.toBeChecked()
  expect(send).toBeDisabled()
  expect(calls.filter(c => c.path.endsWith('/narrative'))).toHaveLength(1)
  fireEvent.click(consent)
  await act(async () => { fireEvent.click(send) })
  expect(calls.filter(c => c.path.endsWith('/narrative'))).toHaveLength(2)
})

test('installer key is used server-side without exposing or requiring the browser key', async () => {
  fetcher.mockImplementation(async (path: string, options: RequestInit) => {
    calls.push({ path, options })
    const data = path.endsWith('/providers')
      ? { ...metadata, installer_key: { available: true, provider: 'deepseek' } }
      : catalog
    return { ok: true, json: async () => ({ data }) }
  })
  render(<ByokPanel />)
  await screen.findByText('Using the key stored by this installation on the server; the key is not returned to the page.')
  expect(screen.queryByLabelText('API key (page memory only)')).toBeNull()
  expect(screen.getByLabelText('Provider')).toBeDisabled()
  const verify = screen.getByRole('button', { name: 'Verify key and load models' })
  expect(verify).toBeEnabled()
  fireEvent.click(verify)
  await screen.findByRole('option', { name: 'fresh-model' })
  const modelCall = calls.find(c => c.path.endsWith('/models'))
  expect(modelCall).toBeTruthy()
  const headers = modelCall!.options.headers as Record<string, string>
  expect(headers['X-TrustForge-Provider-Key']).toBeUndefined()
  expect(JSON.stringify(modelCall!.options.body)).not.toContain(KEY)
})


test('installer mode can switch to a user-supplied key and back without reusing installer credentials', async () => {
  fetcher.mockImplementation(async (path: string, options: RequestInit) => {
    calls.push({ path, options })
    const data = path.endsWith('/providers')
      ? { ...metadata, installer_key: { available: true, provider: 'deepseek' } }
      : catalog
    return { ok: true, json: async () => ({ data }) }
  })
  render(<ByokPanel />)
  await screen.findByText('Using the key stored by this installation on the server; the key is not returned to the page.')
  const mode = screen.getByRole('group', { name: 'Key source' })
  const ownMode = within(mode).getByRole('button', { name: 'Use my own API key' })
  const installerMode = within(mode).getByRole('button', { name: 'Use installer key' })
  expect(installerMode).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByLabelText('Provider')).toBeDisabled()

  fireEvent.click(ownMode)
  expect(ownMode).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByLabelText('Provider')).toBeEnabled()
  const keyInput = screen.getByLabelText('API key (page memory only)')
  expect(keyInput).toHaveValue('')
  fireEvent.change(screen.getByLabelText('Provider'), { target: { value: 'openai' } })
  fireEvent.change(keyInput, { target: { value: KEY } })
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  await screen.findByRole('option', { name: 'fresh-model' })
  const ownCall = calls.filter(c => c.path.endsWith('/models')).at(-1)!
  expect((ownCall.options.headers as Record<string, string>)['X-TrustForge-Provider-Key']).toBe(KEY)
  expect(JSON.parse(ownCall.options.body as string)).toMatchObject({ provider: 'openai' })

  fireEvent.click(installerMode)
  expect(installerMode).toHaveAttribute('aria-pressed', 'true')
  expect(screen.getByLabelText('Provider')).toBeDisabled()
  expect(screen.getByLabelText('Provider')).toHaveValue('deepseek')
  expect(screen.queryByLabelText('API key (page memory only)')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  await waitFor(() => expect(calls.filter(c => c.path.endsWith('/models')).length).toBe(2))
  const installerCall = calls.filter(c => c.path.endsWith('/models')).at(-1)!
  expect((installerCall.options.headers as Record<string, string>)['X-TrustForge-Provider-Key']).toBeUndefined()
  expect(JSON.parse(installerCall.options.body as string)).toMatchObject({ provider: 'deepseek' })

  fireEvent.click(ownMode)
  expect(screen.getByLabelText('API key (page memory only)')).toHaveValue('')
})

test('switching key source aborts the old request and clears model, consent and pending key', async () => {
  fetcher.mockImplementation(async (path: string, options: RequestInit) => {
    calls.push({ path, options })
    const data = path.endsWith('/providers')
      ? { ...metadata, installer_key: { available: true, provider: 'deepseek' } }
      : catalog
    return { ok: true, json: async () => ({ data }) }
  })
  render(<ByokPanel />)
  await screen.findByText('Using the key stored by this installation on the server; the key is not returned to the page.')
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  await screen.findByRole('option', { name: 'fresh-model' })
  fireEvent.change(screen.getByLabelText('Model'), { target: { value: 'fresh-model' } })
  fireEvent.change(screen.getByLabelText('Your question'), { target: { value: 'Explain uncertainty' } })
  const consent = screen.getByRole('checkbox', { name: /I consent/ })
  fireEvent.click(consent)
  expect(consent).toBeChecked()
  fireEvent.click(screen.getByRole('button', { name: 'Use my own API key' }))
  expect(screen.getByLabelText('API key (page memory only)')).toHaveValue('')
  expect(screen.getByLabelText('Model')).toHaveValue('')
  expect(consent).not.toBeChecked()
})

test('switching key source during a pending request aborts that request', async () => {
  fetcher.mockImplementation(async (path: string, options: RequestInit) => {
    calls.push({ path, options })
    const data = path.endsWith('/providers')
      ? { ...metadata, installer_key: { available: true, provider: 'deepseek' } }
      : catalog
    return { ok: true, json: async () => ({ data }) }
  })
  render(<ByokPanel />)
  await screen.findByText('Using the key stored by this installation on the server; the key is not returned to the page.')
  fetcher.mockImplementationOnce((path: string, options: RequestInit) => {
    calls.push({ path, options })
    return new Promise(() => {})
  })
  fireEvent.click(screen.getByRole('button', { name: 'Verify key and load models' }))
  const signal = calls.at(-1)?.options.signal
  fireEvent.click(screen.getByRole('button', { name: 'Use my own API key' }))
  expect(signal?.aborted).toBe(true)
  expect(screen.getByLabelText('Provider')).toBeEnabled()
})
