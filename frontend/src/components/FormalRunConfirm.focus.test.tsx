// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useRef, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FormalRunConfirmDialog } from './FormalRunConfirm'
import { HermesI18nProvider } from '../hermes/hermesI18n'

beforeEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; path=/' })

afterEach(() => vi.restoreAllMocks())

describe('FormalRunConfirm original opener lifecycle', () => {
  it('retains the original node through disabled/re-enabled and callback rerenders, using the latest cancel', async () => {
    const cancel = vi.fn()
    const confirm = vi.fn()
    function Host({ disabled = false, tick = 0 }: { disabled?: boolean; tick?: number }) {
      const [open, setOpen] = useState(false)
      const openerRef = useRef<HTMLButtonElement>(null)
      return <><button ref={openerRef} disabled={disabled} onClick={() => setOpen(true)}>original opener</button>
        {open && <FormalRunConfirmDialog coin="BTC" mode="risk" question="Synthetic focus fixture"
          onConfirm={confirm} onCancel={() => { cancel(tick); setOpen(false) }} />}</>
    }
    const view = render(<HermesI18nProvider><Host /></HermesI18nProvider>)
    const opener = screen.getByRole('button', { name: 'original opener' })
    opener.focus()
    fireEvent.click(opener)
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    view.rerender(<HermesI18nProvider><Host disabled tick={1} /></HermesI18nProvider>)
    view.rerender(<HermesI18nProvider><Host tick={2} /></HermesI18nProvider>)
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener).toBeEnabled()
    expect(cancel).toHaveBeenCalledExactlyOnceWith(2)
    expect(confirm).not.toHaveBeenCalled()
  })

  it('uses the host opener captured before blur and waits one frame for its disabled commit to settle', async () => {
    const opener = document.createElement('button')
    document.body.append(opener)
    opener.focus()
    opener.disabled = true
    opener.blur()
    const cancel = vi.fn()
    const confirm = vi.fn()
    const view = render(<HermesI18nProvider><FormalRunConfirmDialog coin="BTC" mode="risk"
      question="Synthetic explicit opener fixture" returnFocusTarget={opener}
      onConfirm={confirm} onCancel={cancel} /></HermesI18nProvider>)
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(cancel).toHaveBeenCalledTimes(1)
    view.unmount()
    await act(async () => { await Promise.resolve() })
    opener.disabled = false
    await waitFor(() => expect(opener).toHaveFocus())
    expect(confirm).not.toHaveBeenCalled()
    opener.remove()
  })

  it('does not attempt to refocus a disconnected opener after unmount', async () => {
    const cancel = vi.fn()
    const opener = document.createElement('button')
    document.body.append(opener)
    opener.focus()
    const view = render(<HermesI18nProvider><FormalRunConfirmDialog coin="BTC" mode="risk" question="Synthetic disconnected fixture" onConfirm={vi.fn()} onCancel={cancel} /></HermesI18nProvider>)
    const focus = vi.spyOn(opener, 'focus')
    opener.remove()
    view.unmount()
    await act(async () => { await Promise.resolve() })
    expect(focus).not.toHaveBeenCalled()
    expect(cancel).not.toHaveBeenCalled()
  })
})
