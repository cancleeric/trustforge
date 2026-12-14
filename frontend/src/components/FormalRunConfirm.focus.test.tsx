// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { StrictMode, useRef, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FormalRunConfirmDialog } from './FormalRunConfirm'
import { HermesI18nProvider } from '../hermes/hermesI18n'

beforeEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; path=/' })

afterEach(() => vi.restoreAllMocks())

describe('FormalRunConfirm original opener lifecycle', () => {
  it.each(['absent', 'undefined', 'null'] as const)('StrictMode caches the legal optional fallback=%s through cancel and unmount', async (fallback) => {
    const cancel = vi.fn()
    const confirm = vi.fn()
    const targetProps = fallback === 'absent' ? {} : { returnFocusTarget: fallback === 'null' ? null : undefined }
    function Host({ allowDialog }: { allowDialog: boolean }) {
      const [open, setOpen] = useState(false)
      return <><button onClick={() => setOpen(true)}>fallback opener</button>
        {open && allowDialog && <FormalRunConfirmDialog coin="BTC" mode="risk" question="Synthetic fallback fixture"
          {...targetProps} onConfirm={confirm} onCancel={() => { cancel(); setOpen(false) }} />}</>
    }
    const tree = (allow: boolean) => <StrictMode><HermesI18nProvider><Host allowDialog={allow} /></HermesI18nProvider></StrictMode>
    const view = render(tree(true))
    const opener = screen.getByRole('button', { name: 'fallback opener' })
    opener.focus()
    fireEvent.click(opener)
    await act(async () => { await Promise.resolve() })
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    expect(cancel).not.toHaveBeenCalled()
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener.isConnected).toBe(true)
    expect(opener).toBeEnabled()
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
    // A real dialog unmount without a cancel callback also preserves the same
    // still-connected opener, rather than a Confirm node captured by replay.
    fireEvent.click(opener)
    await act(async () => { await Promise.resolve() })
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    view.rerender(tree(false))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener.isConnected).toBe(true)
    expect(opener).toBeEnabled()
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
  })

  it.each([false, true])('StrictMode keeps focus in the open dialog when stale cleanup used RAF=%s', async (disableInitially) => {
    const cancel = vi.fn()
    const confirm = vi.fn()
    function Host({ disableDuringDialog }: { disableDuringDialog: boolean }) {
      const [open, setOpen] = useState(false)
      const openerRef = useRef<HTMLButtonElement>(null)
      return <><button ref={openerRef} disabled={open && disableDuringDialog} onClick={() => setOpen(true)}>strict opener</button>
        {open && <FormalRunConfirmDialog coin="BTC" mode="risk" question="Synthetic StrictMode fixture"
          returnFocusTarget={openerRef.current} onConfirm={confirm}
          onCancel={() => { cancel(); setOpen(false) }} />}</>
    }
    const tree = (disabled: boolean) => <StrictMode><HermesI18nProvider><Host disableDuringDialog={disabled} /></HermesI18nProvider></StrictMode>
    const view = render(tree(disableInitially))
    const opener = screen.getByRole('button', { name: 'strict opener' })
    opener.focus()
    const focus = vi.spyOn(opener, 'focus')
    fireEvent.click(opener)
    await act(async () => { await Promise.resolve() })
    // Let a queued first-cleanup RAF run only after the same opener is enabled.
    // This exercises both stale-microtask and stale-RAF return-focus paths.
    if (disableInitially) view.rerender(tree(false))
    await act(async () => { await new Promise<void>((resolve) => requestAnimationFrame(() => resolve())) })
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
    expect(cancel).not.toHaveBeenCalled()
    expect(confirm).not.toHaveBeenCalled()
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener.isConnected).toBe(true)
    expect(opener).toBeEnabled()
    expect(cancel).toHaveBeenCalledTimes(1)
    expect(confirm).not.toHaveBeenCalled()
  })

  it('does not steal focus from another control after the dialog is removed', async () => {
    const opener = document.createElement('button')
    const other = document.createElement('button')
    document.body.append(opener, other)
    try {
      opener.focus()
      const view = render(<HermesI18nProvider><FormalRunConfirmDialog coin="BTC" mode="risk"
        question="Synthetic other-focus fixture" onConfirm={vi.fn()} onCancel={vi.fn()} /></HermesI18nProvider>)
      const focus = vi.spyOn(opener, 'focus')
      other.focus()
      view.unmount()
      await act(async () => { await Promise.resolve() })
      expect(other).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    } finally { opener.remove(); other.remove() }
  })

  it('does not refocus an opener in an inert subtree after unmount', async () => {
    const section = document.createElement('section')
    const opener = document.createElement('button')
    section.append(opener)
    document.body.append(section)
    try {
      opener.focus()
      const view = render(<HermesI18nProvider><FormalRunConfirmDialog coin="BTC" mode="risk"
        question="Synthetic inert fixture" onConfirm={vi.fn()} onCancel={vi.fn()} /></HermesI18nProvider>)
      const focus = vi.spyOn(opener, 'focus')
      section.setAttribute('inert', '')
      view.unmount()
      await act(async () => { await Promise.resolve() })
      expect(focus).not.toHaveBeenCalled()
    } finally { section.remove() }
  })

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
  it.each(['button', 'textarea'] as const)('returns to the current visible %s when the host opener became hidden', async (kind) => {
    function Host() {
      const [open, setOpen] = useState(false)
      const [moduleOpen, setModuleOpen] = useState(false)
      const original = useRef<HTMLElement>(null)
      const current = useRef<HTMLElement>(null)
      const start = () => { setModuleOpen(true); setOpen(true) }
      return <>
        {kind === 'button'
          ? <button ref={node => { original.current = node }} style={{ display: moduleOpen ? 'none' : undefined }} onClick={start}>original task</button>
          : <textarea ref={node => { original.current = node }} aria-label="original task" style={{ display: moduleOpen ? 'none' : undefined }} onKeyDown={e => { if (e.key === 'Enter') start() }} />}
        {moduleOpen && (kind === 'button' ? <button ref={node => { current.current = node }}>current task</button> : <textarea ref={node => { current.current = node }} aria-label="current task" />)}
        {open && <FormalRunConfirmDialog coin="BTC" mode="risk" question="Synthetic responsive task"
          returnFocusTarget={original.current} returnFocusFallback={() => current.current}
          onConfirm={vi.fn()} onCancel={() => setOpen(false)} />}
      </>
    }
    render(<StrictMode><HermesI18nProvider><Host /></HermesI18nProvider></StrictMode>)
    const original = screen.getByRole(kind === 'button' ? 'button' : 'textbox', { name: 'original task' })
    original.focus()
    if (kind === 'button') fireEvent.click(original)
    else fireEvent.keyDown(original, { key: 'Enter' })
    await act(async () => { await Promise.resolve() })
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(screen.getByRole(kind === 'button' ? 'button' : 'textbox', { name: 'current task' })).toHaveFocus())
    expect(original.isConnected).toBe(true)
    expect(original).not.toBeVisible()
  })

  it.each(['disabled', 'inert', 'other-focus'] as const)('does not bypass fallback %s protection', async (guard) => {
    const opener = document.createElement('button')
    const current = document.createElement('button')
    const other = document.createElement('button')
    const section = document.createElement('section')
    section.append(current)
    document.body.append(opener, section, other)
    try {
      opener.focus()
      opener.style.display = 'none'
      if (guard === 'disabled') current.disabled = true
      if (guard === 'inert') section.setAttribute('inert', '')
      const view = render(<StrictMode><HermesI18nProvider><FormalRunConfirmDialog coin="BTC" mode="risk"
        question="Synthetic fallback guard" returnFocusTarget={opener} returnFocusFallback={() => current}
        onConfirm={vi.fn()} onCancel={vi.fn()} /></HermesI18nProvider></StrictMode>)
      await act(async () => { await Promise.resolve() })
      expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
      const focus = vi.spyOn(current, 'focus')
      if (guard === 'other-focus') other.focus()
      view.unmount()
      await act(async () => { await new Promise<void>(resolve => requestAnimationFrame(() => resolve())) })
      expect(focus).not.toHaveBeenCalled()
      if (guard === 'other-focus') expect(other).toHaveFocus()
    } finally { opener.remove(); section.remove(); other.remove() }
  })

})
