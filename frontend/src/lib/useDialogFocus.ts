import { useEffect, useRef } from 'react'

/** Keep keyboard navigation in a mounted dialog and restore its visible opener. */
export function useDialogFocus<T extends HTMLElement = HTMLElement>(open: boolean, onClose: () => void, fallbackSelector?: string) {
  const dialog = useRef<T>(null)
  const close = useRef(onClose)
  close.current = onClose
  useEffect(() => {
    const root = dialog.current
    if (!open || !root) return
    const opener = document.activeElement instanceof HTMLElement && document.activeElement !== document.body && document.activeElement !== document.documentElement ? document.activeElement : null
    const controls = () => Array.from(root.querySelectorAll<HTMLElement>('button:not(:disabled), a[href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex="0"]')).filter((item) => item.tabIndex >= 0)
    const first = () => root.querySelector<HTMLElement>('[data-dialog-initial-focus]') ?? controls()[0] ?? root
    first().focus()
    const keyboard = (event: KeyboardEvent) => {
      if (event.isComposing) return
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close.current(); return }
      if (event.key !== 'Tab') return
      const items = controls()
      const index = items.indexOf(document.activeElement as HTMLElement)
      if (!items.length) { event.preventDefault(); root.focus(); return }
      if (event.shiftKey && index <= 0) { event.preventDefault(); items.at(-1)?.focus() }
      else if (!event.shiftKey && (index < 0 || index === items.length - 1)) { event.preventDefault(); items[0].focus() }
    }
    const contain = (event: FocusEvent) => {
      if (event.target instanceof Node && !root.contains(event.target)) first().focus()
    }
    document.addEventListener('keydown', keyboard, true)
    document.addEventListener('focusin', contain)
    return () => {
      document.removeEventListener('keydown', keyboard, true)
      document.removeEventListener('focusin', contain)
      const fallback = fallbackSelector ? Array.from(document.querySelectorAll<HTMLElement>(fallbackSelector)).find((item) => item.getClientRects().length > 0) : null
      const target = opener?.isConnected && opener.getClientRects().length ? opener : fallback ?? opener
      if (target?.isConnected) target.focus()
    }
  }, [open, fallbackSelector])
  return dialog
}
