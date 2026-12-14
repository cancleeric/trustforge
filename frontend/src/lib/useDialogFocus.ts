import { useEffect, useRef } from 'react'

const dialogs: HTMLElement[] = []
const controlSelector = 'button, a[href], input:not([type="hidden"]), select, textarea, [tabindex]'

function available(element: HTMLElement) {
  if (!element.isConnected || element.matches(':disabled')) return false
  for (let node: HTMLElement | null = element; node; node = node.parentElement) {
    const style = getComputedStyle(node)
    if (node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true'
      || style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false
  }
  return true
}

/** Keep keyboard focus in the top mounted dialog, then return to its opener. */
export function useDialogFocus<T extends HTMLElement>(open: boolean, onClose: () => void) {
  const dialog = useRef<T>(null)
  const close = useRef(onClose)
  close.current = onClose

  useEffect(() => {
    const root = dialog.current
    if (!open || !root) return
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const controls = () => Array.from(root.querySelectorAll<HTMLElement>(controlSelector))
      .filter((item) => item.tabIndex >= 0 && available(item))
    const first = () => controls().find((item) => item.hasAttribute('data-dialog-initial-focus')) ?? controls()[0] ?? root
    const nativeModalOwnsFocus = () => Array.from(document.querySelectorAll<HTMLDialogElement>('dialog[open]'))
      .some((native) => {
        if (native.contains(root)) return false
        try { return native.matches(':modal') }
        catch { return true } // Older selector engines: yield conservatively to an open native dialog.
      })
    dialogs.push(root)
    if (!nativeModalOwnsFocus()) first().focus()

    const keyboard = (event: KeyboardEvent) => {
      if (dialogs.at(-1) !== root || !root.isConnected || event.isComposing || nativeModalOwnsFocus()) return
      if (event.key === 'Escape') {
        event.preventDefault()
        event.stopPropagation()
        close.current()
      } else if (event.key === 'Tab') {
        const items = controls()
        const index = items.indexOf(document.activeElement as HTMLElement)
        if (!items.length) { event.preventDefault(); root.focus() }
        else if (event.shiftKey && index <= 0) { event.preventDefault(); items.at(-1)?.focus() }
        else if (!event.shiftKey && (index < 0 || index === items.length - 1)) { event.preventDefault(); items[0].focus() }
      }
    }
    const contain = (event: FocusEvent) => {
      if (dialogs.at(-1) === root && root.isConnected && !nativeModalOwnsFocus()
        && event.target instanceof Node && !root.contains(event.target)) first().focus()
    }
    document.addEventListener('keydown', keyboard, true)
    document.addEventListener('focusin', contain)
    return () => {
      const wasTop = dialogs.at(-1) === root
      dialogs.splice(dialogs.indexOf(root), 1)
      document.removeEventListener('keydown', keyboard, true)
      document.removeEventListener('focusin', contain)
      if (!wasTop || nativeModalOwnsFocus()) return
      const parent = dialogs.at(-1)
      const fallback = Array.from(document.querySelectorAll<HTMLElement>('.hermes-rail-nav-trigger, .app-header-nav-trigger'))
        .find(available)
      const target = opener && opener !== document.body && available(opener) ? opener : fallback
      if (parent && (!target || !parent.contains(target))) {
        const inside = Array.from(parent.querySelectorAll<HTMLElement>(controlSelector))
          .find((item) => item.tabIndex >= 0 && available(item))
        const restore = inside ?? parent
        restore.focus()
      } else target?.focus()
    }
  }, [open])
  return dialog
}
