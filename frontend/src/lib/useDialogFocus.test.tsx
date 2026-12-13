// @vitest-environment jsdom
import { StrictMode, useState } from 'react'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import DiandianOnboarding from '../components/DiandianOnboarding'
import HermesOnboarding from '../hermes/HermesOnboarding'
import HermesUpgradeShip from '../hermes/HermesUpgradeShip'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { useDialogFocus } from './useDialogFocus'

afterEach(cleanup)

type Kind = 'diandian' | 'hermes' | 'upgrade'
function ActualHost({ kind, removeOpener = false }: { kind: Kind; removeOpener?: boolean }) {
  const [open, setOpen] = useState(false)
  const close = () => setOpen(false)
  return <HermesI18nProvider>
    <button className="hermes-rail-nav-trigger" hidden>Hidden navigation</button>
    <button className="app-header-nav-trigger">Visible navigation</button>
    {(!open || !removeOpener) && <button onClick={() => setOpen(true)}>Open dialog</button>}
    <button>Outside</button>
    {kind === 'hermes' ? <HermesOnboarding open={open} onClose={close} />
      : open && (kind === 'diandian' ? <DiandianOnboarding onClose={close} />
        : <HermesUpgradeShip data={null} loading={false} onClose={close} onRefresh={vi.fn()} />)}
  </HermesI18nProvider>
}

it.each<Kind>(['diandian', 'hermes', 'upgrade'])('contains and returns keyboard focus in actual %s dialog across repeated opens', (kind) => {
  render(<StrictMode><ActualHost kind={kind} /></StrictMode>)
  const opener = screen.getByRole('button', { name: 'Open dialog' })
  for (let cycle = 0; cycle < 2; cycle += 1) {
    opener.focus()
    fireEvent.click(opener)
    const dialog = screen.getByRole('dialog')
    const buttons = within(dialog).getAllByRole('button').filter((item) => item.tabIndex >= 0)
    const first = buttons[0]
    const last = buttons.at(-1)!
    expect(dialog.contains(document.activeElement)).toBe(true)
    first.focus()
    fireEvent.keyDown(first, { key: 'Tab', shiftKey: true })
    expect(last).toHaveFocus()
    fireEvent.keyDown(last, { key: 'Tab' })
    expect(first).toHaveFocus()
    screen.getByRole('button', { name: 'Outside' }).focus()
    expect(dialog.contains(document.activeElement)).toBe(true)
    fireEvent.keyDown(document.activeElement!, { key: 'Escape', isComposing: true })
    expect(dialog).toBeInTheDocument()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(opener).toHaveFocus()
  }
})

it.each<Kind>(['diandian', 'hermes', 'upgrade'])('returns to visible current navigation if %s opener disappears', (kind) => {
  render(<ActualHost kind={kind} removeOpener />)
  const opener = screen.getByRole('button', { name: 'Open dialog' })
  opener.focus()
  fireEvent.click(opener)
  expect(opener.isConnected).toBe(false)
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(screen.getByRole('button', { name: 'Visible navigation' })).toHaveFocus()
})

function EmptyDialog({ close }: { close: () => void }) {
  const ref = useDialogFocus<HTMLDivElement>(true, close)
  return <div ref={ref} role="dialog" tabIndex={-1}>
    <button disabled>Disabled</button>
    <div style={{ display: 'none' }}><button>CSS hidden</button></div>
    <div hidden><button>Hidden ancestor</button></div>
    <input type="hidden" />
  </div>
}

it('keeps an empty dialog on its root and uses the latest close callback without resetting focus', () => {
  const firstClose = vi.fn()
  const nextClose = vi.fn()
  const view = render(<EmptyDialog close={firstClose} />)
  const dialog = screen.getByRole('dialog')
  expect(dialog).toHaveFocus()
  fireEvent.keyDown(dialog, { key: 'Tab' })
  expect(dialog).toHaveFocus()
  view.rerender(<EmptyDialog close={nextClose} />)
  fireEvent.keyDown(dialog, { key: 'Escape' })
  expect(firstClose).not.toHaveBeenCalled()
  expect(nextClose).toHaveBeenCalledOnce()
  view.unmount()
  const outside = document.createElement('button')
  document.body.append(outside)
  outside.focus()
  expect(outside).toHaveFocus()
  outside.remove()
})

function ChildDialog({ close }: { close: () => void }) {
  const ref = useDialogFocus<HTMLDivElement>(true, close)
  return <div ref={ref} role="dialog" aria-label="Child" tabIndex={-1}><button>Child control</button></div>
}

function ParentDialog({ close }: { close: () => void }) {
  const ref = useDialogFocus<HTMLDivElement>(true, close)
  const [child, setChild] = useState(false)
  return <div ref={ref} role="dialog" aria-label="Parent" tabIndex={-1}>
    <button onClick={() => setChild(true)}>Open child</button>
    {child && <ChildDialog close={() => setChild(false)} />}
  </div>
}

function NestedHost() {
  const [open, setOpen] = useState(false)
  return <><button onClick={() => setOpen(true)}>Open parent</button>
    {open && <ParentDialog close={() => setOpen(false)} />}</>
}

it('lets only the top dialog handle focus and Escape, restoring the underlying opener first', () => {
  render(<NestedHost />)
  const outer = screen.getByRole('button', { name: 'Open parent' })
  outer.focus()
  fireEvent.click(outer)
  const inner = screen.getByRole('button', { name: 'Open child' })
  expect(inner).toHaveFocus()
  fireEvent.click(inner)
  expect(screen.getByRole('button', { name: 'Child control' })).toHaveFocus()
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(screen.queryByRole('dialog', { name: 'Child' })).not.toBeInTheDocument()
  expect(inner).toHaveFocus()
  fireEvent.keyDown(inner, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(outer).toHaveFocus()
})
