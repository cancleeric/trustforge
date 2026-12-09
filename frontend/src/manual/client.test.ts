import { afterEach, describe, expect, it, vi } from 'vitest'
import { readRun, submitRun } from './client'

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

function stalledFetch(_path: string, options: RequestInit) {
  return new Promise<Response>((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => reject(new Error('aborted')))
  })
}

describe('manual client request bounds', () => {
  it('aborts submission at 20s and reports unknown persistence, without retrying', async () => {
    vi.useFakeTimers()
    const fetcher = vi.fn(stalledFetch)
    vi.stubGlobal('fetch', fetcher)
    const pending = expect(submitRun({ coin: 'BTC', query: 'test', claims: [] })).rejects.toThrow('保存結果未知')
    await vi.advanceTimersByTimeAsync(20_000)
    await pending
    expect(fetcher).toHaveBeenCalledTimes(1)
  })

  it('rejects a non-canonical UUID before any network request', async () => {
    const fetcher = vi.fn()
    vi.stubGlobal('fetch', fetcher)
    await expect(readRun('550E8400-E29B-41D4-A716-446655440000')).rejects.toThrow('小寫 UUID')
    expect(fetcher).not.toHaveBeenCalled()
  })
})
