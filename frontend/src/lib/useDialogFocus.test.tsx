// @vitest-environment jsdom
import { useState } from 'react'
import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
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
