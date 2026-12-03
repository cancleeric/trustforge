// @vitest-environment jsdom
import { useState } from 'react'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { useDialogFocus } from './useDialogFocus'

function Host() {
  const [open, setOpen] = useState(false)
  const ref = useDialogFocus<HTMLDivElement>(open, () => setOpen(false))
  return <><button onClick={() => setOpen(true)}>Open help</button><button>Background</button>{open && <div ref={ref} role="dialog" tabIndex={-1}><button data-dialog-initial-focus>First</button><button onClick={() => setOpen(false)}>Close</button></div>}</>
}

it('moves focus into the dialog, wraps Tab, contains background focus and restores its opener', () => {
  render(<Host />)
  const opener = screen.getByRole('button', { name: 'Open help' })
  opener.focus()
  fireEvent.click(opener)
  const first = screen.getByRole('button', { name: 'First' })
  const last = screen.getByRole('button', { name: 'Close' })
  expect(first).toHaveFocus()
  fireEvent.keyDown(first, { key: 'Tab', shiftKey: true })
  expect(last).toHaveFocus()
  fireEvent.keyDown(last, { key: 'Tab' })
  expect(first).toHaveFocus()
  screen.getByRole('button', { name: 'Background' }).focus()
  expect(first).toHaveFocus()
  fireEvent.keyDown(first, { key: 'Escape', isComposing: true })
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  fireEvent.keyDown(first, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(opener).toHaveFocus()
})

function AutoDialog() {
  const [open, setOpen] = useState(true)
  const ref = useDialogFocus<HTMLDivElement>(open, () => setOpen(false), '#auto-return')
  return <><button id="auto-return">Continue</button>{open && <div ref={ref} role="dialog"><button>Inside</button></div>}</>
}

it('restores a visible fallback after an automatic dialog opened from body', () => {
  const rects = vi.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue([{}] as unknown as DOMRectList)
  try {
    document.body.focus()
    render(<AutoDialog />)
    expect(screen.getByRole('button', { name: 'Inside' })).toHaveFocus()
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.getByRole('button', { name: 'Continue' })).toHaveFocus()
  } finally { rects.mockRestore() }
})
