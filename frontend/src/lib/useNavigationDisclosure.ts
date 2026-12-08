import { useRef, useState, type FocusEvent, type KeyboardEvent } from 'react'

export function useNavigationDisclosure() {
  const [expanded, setExpanded] = useState(false)
  const triggerRef = useRef<HTMLButtonElement>(null)

  function dismiss() {
    if (!expanded) return
    setExpanded(false)
    triggerRef.current?.focus()
  }

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== 'Escape' || !expanded) return
    event.stopPropagation()
    dismiss()
  }

  function onBlur(event: FocusEvent<HTMLElement>) {
    if (expanded && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) {
      setExpanded(false)
    }
  }

  return { expanded, triggerRef, dismiss, onKeyDown, onBlur, toggle: () => setExpanded((previous) => !previous) }
}
