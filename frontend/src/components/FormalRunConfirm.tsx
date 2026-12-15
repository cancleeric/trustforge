import { useEffect, useId, useRef, type CSSProperties } from 'react'
import { modeLabel, useHermesI18n } from '../hermes/hermesI18n'

export function FormalRunConfirmDialog({ coin, mode, question, onConfirm, onCancel, returnFocusTarget, returnFocusFallback }: { coin: string; mode: string; question: string; onConfirm: () => void; onCancel: () => void; returnFocusTarget?: HTMLElement | null; returnFocusFallback?: () => HTMLElement | null }) {
  const { t } = useHermesI18n()
  const dialogRef = useRef<HTMLDivElement>(null)
  const confirmRef = useRef<HTMLButtonElement>(null)
  const confirming = useRef(false)
  const costHintId = useId()
  const openerRef = useRef(returnFocusTarget)
  const fallbackRef = useRef(returnFocusFallback)
  fallbackRef.current = returnFocusFallback
  const focusGenerationRef = useRef(0)
  const cancelRef = useRef(onCancel)
  cancelRef.current = onCancel

  useEffect(() => {
    // StrictMode replay invalidates deferred restores from the prior setup.
    const generation = ++focusGenerationRef.current
    // The host remembers its actual opener before its loading/disabled commit.
    // Capture once: callback rerenders must not replace that node with Confirm.
    // Persist the fallback too, so replay cannot recapture Confirm itself.
    openerRef.current ??= document.activeElement as HTMLElement | null
    const previouslyFocused = openerRef.current
    const dialog = dialogRef.current
    confirmRef.current?.focus()
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') cancelRef.current()
      if (e.key !== 'Tab') return
      const focusable = Array.from(dialogRef.current?.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])') ?? [])
      if (!focusable.length) return
      const first = focusable[0]
      const last = focusable[focusable.length - 1]
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault()
        last.focus()
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault()
        first.focus()
      }
    }
    const visible = (target: HTMLElement | null | undefined) => {
      if (!target?.isConnected) return false
      for (let node: HTMLElement | null = target; node; node = node.parentElement) {
        const style = getComputedStyle(node)
        if (node.hidden || style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') return false
      }
      return true
    }
    // A responsive host can keep the old opener connected but hidden. Only
    // that host may supply the current equivalent control through an explicit ref.
    const target = () => visible(previouslyFocused) ? previouslyFocused : fallbackRef.current?.()
    const restoreFocus = () => {
      if (focusGenerationRef.current !== generation) return
      const current = target()
      if (!visible(current) || !current || current.matches(':disabled') || current.closest('[inert]')) return
      const active = document.activeElement
      if (active !== document.body && active !== document.documentElement && active !== previouslyFocused && !dialog?.contains(active)) return
      current.focus({ preventScroll: true })
    }
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('keydown', handleKeyDown)
      // Let the host's cancel/URL commit settle; never enable a control or
      // change busy/run state merely to focus it. One frame covers a pending
      // disabled→enabled commit, without waiting for a later running job.
      queueMicrotask(() => {
        if (target()?.matches(':disabled')) requestAnimationFrame(restoreFocus)
        else restoreFocus()
      })
    }
  }, [])

  const handleConfirm = () => {
    if (confirming.current) return
    confirming.current = true
    onConfirm()
  }

  return (
    <div role="dialog" aria-modal="true" aria-label={t('fcAriaLabel')} className="fixed inset-0 z-[60] flex items-center justify-center bg-black/70 p-5" onClick={onCancel}>
      <div ref={dialogRef} className="tf-readable hermes-clip max-h-[calc(100dvh-2.5rem)] w-full max-w-[480px] overflow-y-auto rounded-[14px] border border-tf-accent/30 p-5 shadow-2xl sm:p-6" style={{ background: 'var(--color-tf-panel)' }} onClick={(e) => e.stopPropagation()}>
        <p className="text-[10.5px] font-semibold uppercase tracking-[0.22em] text-tf-link">{t('fcTitle')}</p>
        <dl className="mt-4 grid gap-2 text-sm">
          <div className="flex min-w-0 gap-2">
            <dt className="text-tf-muted">{t('fcAssetLabel')}</dt>
            <dd className="text-tf-text">{coin}</dd>
          </div>
          <div className="flex min-w-0 gap-2">
            <dt className="text-tf-muted">{t('fcIntentLabel')}</dt>
            <dd className="text-tf-text">{modeLabel(mode, t)}</dd>
          </div>
          <div className="flex min-w-0 gap-2">
            <dt className="text-tf-muted">{t('fcModeLabel')}</dt>
            <dd className="text-tf-text">{t('fcModeValue')}</dd>
          </div>
          <div className="flex min-w-0 gap-2">
            <dt className="text-tf-muted">{t('fcQuestionLabel')}</dt>
            <dd className="min-w-0 break-words text-tf-text">{question}</dd>
          </div>
        </dl>
        <p className="mt-4 rounded-md border border-tf-warn/40 bg-tf-warn/10 p-3 text-sm text-tf-text2">{t('fcWarning')}</p>
        <p id={costHintId} className="mt-3 text-sm text-tf-text2">{t('fcCostNotice')}</p>
        <div className="mt-5 flex flex-wrap justify-end gap-3">
          <button type="button" onClick={onCancel} className="tf-action tf-action-secondary">{t('fcCancel')}</button>
          <button type="button" ref={confirmRef} aria-describedby={costHintId} onClick={handleConfirm} className="tf-action tf-action-primary">{t('fcConfirm')}</button>
        </div>
      </div>
    </div>
  )
}

export function ReconnectingBanner() {
  const { t } = useHermesI18n()
  const style = {
    '--tf-state-color': 'var(--color-tf-link)',
    borderColor: 'var(--color-tf-link)',
    backgroundColor: 'color-mix(in srgb, var(--color-tf-link) 8%, transparent)',
  } as CSSProperties
  return (
    <div role="status" className="tf-reconnecting-state flex items-center gap-3 rounded-lg border p-4 text-sm" style={style}>
      <span className="tf-loading-scan" aria-hidden="true" />
      <div>
        <p className="font-semibold" style={{ color: 'var(--color-tf-link)' }}>{t('reconnectingBanner')}</p>
        <p className="mt-1 text-xs text-tf-text2">{t('reconnectingBannerHint')}</p>
      </div>
    </div>
  )
}

export function PartialResultBanner() {
  const { t } = useHermesI18n()
  const style = {
    '--tf-state-color': 'var(--color-tf-warn)',
    borderColor: 'var(--color-tf-warn)',
    backgroundColor: 'color-mix(in srgb, var(--color-tf-warn) 8%, transparent)',
  } as CSSProperties
  return (
    <div role="status" className="tf-partial-state flex items-start gap-3 rounded-lg border p-4 text-sm" style={style}>
      <span aria-hidden="true">⚠</span>
      <div>
        <p className="font-semibold" style={{ color: 'var(--color-tf-warn)' }}>{t('partialBanner')}</p>
        <p className="mt-1 text-xs text-tf-text2">{t('partialBannerHint')}</p>
      </div>
    </div>
  )
}
