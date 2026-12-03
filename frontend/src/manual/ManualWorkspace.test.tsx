// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ManualWorkspace from './ManualWorkspace'

const run = {
  run_id: '550e8400-e29b-41d4-a716-446655440000', created_at: '2026-12-02T12:00:00Z',
  mode: 'manual_rules', kernel_version: '2.2.0', persisted: true, llm_used: false,
  claims: [{ text: '<script>not executable</script>', trust: 0.75, components: { source: 0.65 }, manip_flags: [] }],
  limitations: ['人工提供，未獨立驗證'],
  input: { coin: 'ETH', query: '舊案保存的問題', claims: [{ text: '舊案主張', document: {
    kind: 'news', source: '舊案保存來源', text: '舊案證據原文', timestamp: '2020-01-01T00:00:00Z', url: 'https://example.com/evidence',
  }, independent_sources: ['獨立來源A'] }] },
}
function response(value: unknown) { return { ok: true, json: async () => value } as Response }
afterEach(() => { vi.unstubAllGlobals() })

describe('manual-only workspace', () => {
  it('loads capabilities but never starts analysis or legacy polling', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ mode: 'manual_rules', llm: false, background_work: false }))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    await screen.findByRole('button', { name: /執行評分並保存/ })
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(fetcher.mock.calls[0][0]).toBe('/api/capabilities')
    expect(screen.getByText(/分數不是事實真偽判定/)).toBeInTheDocument()
  })

  it('fails closed if the endpoint is not manual-only', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ mode: 'manual_rules', llm: true, background_work: false }))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    expect(await screen.findByRole('alert')).toHaveTextContent('不是已核對的手動模式')
    expect(screen.getByRole('button', { name: /正在確認服務/ })).toBeDisabled()
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('submits only on action and displays real persisted scores as text', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response({ mode: 'manual_rules', llm: false, background_work: false }))
      .mockResolvedValueOnce(response(run))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    await screen.findByRole('button', { name: /執行評分並保存/ })
    fireEvent.change(screen.getByLabelText('評估問題'), { target: { value: '評估 Bitcoin' } })
    fireEvent.change(screen.getByLabelText('要評估的主張'), { target: { value: 'Bitcoin price increased' } })
    fireEvent.change(screen.getByLabelText('證據原文'), { target: { value: 'A human supplied passage' } })
    fireEvent.change(screen.getByLabelText('來源名稱'), { target: { value: 'Example' } })
    fireEvent.change(screen.getByLabelText('證據發布時間'), { target: { value: '2020-01-01T12:00' } })
    fireEvent.click(screen.getByRole('button', { name: /執行評分並保存/ }))
    expect(await screen.findByText('75.0')).toBeInTheDocument()
    expect(screen.getByText('<script>not executable</script>')).toBeInTheDocument()
    expect(document.querySelector('script')).toBeNull()
    const [path, options] = fetcher.mock.calls[1]
    expect(path).toBe('/api/manual/runs')
    expect(options.method).toBe('POST')
    const body = JSON.parse(options.body)
    expect(body.claims[0].document.timestamp).toMatch(/Z$/)
    expect(body.claims[0].independent_sources).toEqual([])
    expect(screen.getByDisplayValue(run.run_id)).toBeInTheDocument()
  })

  it('does not label a failed persistence response as saved', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response({ mode: 'manual_rules', llm: false, background_work: false }))
      .mockResolvedValueOnce(response({ ...run, persisted: false }))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    await screen.findByRole('button', { name: /執行評分並保存/ })
    fireEvent.change(screen.getByLabelText('分析識別碼'), { target: { value: run.run_id } })
    fireEvent.click(screen.getByRole('button', { name: '讀取成果' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('未通過完整性檢查')
    expect(screen.queryByText('✓ 已保存，可依識別碼重新讀回')).toBeNull()
  })

  it('reads a different run using its saved evidence, never the current form values', async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(response({ mode: 'manual_rules', llm: false, background_work: false }))
      .mockResolvedValueOnce(response(run))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    await screen.findByRole('button', { name: /執行評分並保存/ })
    fireEvent.change(screen.getByLabelText('來源名稱'), { target: { value: '目前未提交來源' } })
    fireEvent.change(screen.getByLabelText('分析識別碼'), { target: { value: run.run_id } })
    fireEvent.click(screen.getByRole('button', { name: '讀取成果' }))
    expect(await screen.findByText('舊案證據原文')).toBeInTheDocument()
    expect(screen.getByText('舊案保存來源 · news')).toBeInTheDocument()
    expect(screen.getByText('舊案保存的問題')).toBeInTheDocument()
    expect(screen.getByText('獨立來源A')).toBeInTheDocument()
    expect(screen.getByDisplayValue('目前未提交來源')).toBeInTheDocument()
    expect(screen.getByText(/任何知道分析識別碼的人/)).toBeInTheDocument()
    expect(fetcher.mock.calls[1][0]).toBe('/api/manual/runs/result')
    expect(fetcher.mock.calls[1][1]?.headers).toEqual({ 'X-TrustForge-Run-Id': run.run_id })
  })

  it('rejects an invalid readback id without a backend request', async () => {
    const fetcher = vi.fn().mockResolvedValue(response({ mode: 'manual_rules', llm: false, background_work: false }))
    vi.stubGlobal('fetch', fetcher)
    render(<ManualWorkspace />)
    await screen.findByRole('button', { name: /執行評分並保存/ })
    fireEvent.change(screen.getByLabelText('分析識別碼'), { target: { value: '../private' } })
    fireEvent.click(screen.getByRole('button', { name: '讀取成果' }))
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('有效的分析識別碼'))
    expect(fetcher).toHaveBeenCalledTimes(1)
  })
})
