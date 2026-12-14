// @vitest-environment jsdom
import { useState } from 'react'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { ByokDialog } from '../components/ByokPanel'
import HermesUpgradeShip from '../hermes/HermesUpgradeShip'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { BYOK_PROVIDERS } from './byok'

const nativeModals = new Set<HTMLDialogElement>()
const dialogPrototype = HTMLDialogElement.prototype
const originalShowModal = Object.getOwnPropertyDescriptor(dialogPrototype, 'showModal')
const originalClose = Object.getOwnPropertyDescriptor(dialogPrototype, 'close')

beforeEach(() => {
  document.cookie = 'trustforge_hermes_locale=en; path=/'
  nativeModals.clear()
  const matches = Element.prototype.matches
  vi.spyOn(Element.prototype, 'matches').mockImplementation(function (this: Element, selector) {
    if (selector === ':modal' && this instanceof HTMLDialogElement) return nativeModals.has(this)
    return matches.call(this, selector)
  })
  // jsdom has no native top layer, inertness or Escape default. These stubs
  // supply only the UA modal predicate and initial focus; real Chrome is a
  // separate acceptance gate, not something this fixture claims to implement.
  Object.defineProperty(dialogPrototype, 'showModal', { configurable: true, value: function (this: HTMLDialogElement) {
    this.open = true
    nativeModals.add(this)
    this.querySelector<HTMLElement>('button[autofocus], button')?.focus()
  } })
  Object.defineProperty(dialogPrototype, 'close', { configurable: true, value: function (this: HTMLDialogElement) {
    this.open = false
    nativeModals.delete(this)
    this.dispatchEvent(new Event('close'))
  } })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (!path.endsWith('/providers')) throw new Error('No provider request allowed in focus regression')
    return { ok: true, json: async () => ({ data: { enabled: false, providers: BYOK_PROVIDERS } }) }
  }))
})

afterEach(() => {
  cleanup()
  nativeModals.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  if (originalShowModal) Object.defineProperty(dialogPrototype, 'showModal', originalShowModal)
  else Reflect.deleteProperty(dialogPrototype, 'showModal')
  if (originalClose) Object.defineProperty(dialogPrototype, 'close', originalClose)
  else Reflect.deleteProperty(dialogPrototype, 'close')
})

function ActualHost({ shipInitially = true, nativeInitially = false, shipClose = vi.fn() }: {
  shipInitially?: boolean; nativeInitially?: boolean; shipClose?: () => void
}) {
  const [ship, setShip] = useState(shipInitially)
  const [native, setNative] = useState(nativeInitially)
  return <HermesI18nProvider>
    <button onClick={() => setNative(true)}>Open LLM</button>
    <button onClick={() => setShip((value) => !value)}>Toggle ship</button>
    <button>Outside</button>
    {ship && <HermesUpgradeShip data={null} loading={false} onClose={() => { shipClose(); setShip(false) }} onRefresh={vi.fn()} />}
    {native && <ByokDialog onClose={() => setNative(false)} />}
  </HermesI18nProvider>
}

function key(target: Element, name: string, shiftKey = false) {
  const event = new KeyboardEvent('keydown', { key: name, shiftKey, bubbles: true, cancelable: true })
  fireEvent(target, event)
  return event
}

async function nativeDialog() {
  await screen.findByText('User-key interpretation is currently disabled')
  return document.querySelector<HTMLDialogElement>('dialog.byok-dialog')!
}

it('yields focus and Tab/Escape to actual native BYOK over the actual ship, then resumes the ship trap', async () => {
  const shipClose = vi.fn()
  render(<ActualHost shipClose={shipClose} />)
  const ship = document.querySelector<HTMLElement>('.hermes-upgrade-overlay')!
  const shipButton = within(ship).getByRole('button')
  expect(shipButton).toHaveFocus()
  fireEvent.click(screen.getByRole('button', { name: 'Open LLM' }))
  const native = await nativeDialog()
  const nativeButton = within(native).getByRole('button')
  expect(nativeButton).toHaveFocus()
  expect(key(nativeButton, 'Tab').defaultPrevented).toBe(false)
  expect(key(nativeButton, 'Tab', true).defaultPrevented).toBe(false)
  expect(key(nativeButton, 'Escape').defaultPrevented).toBe(false)
  expect(shipClose).not.toHaveBeenCalled()
  expect(ship).toBeInTheDocument()
  expect(native.open).toBe(true)
  expect(nativeButton).toHaveFocus()
  // Drive the UA cancel boundary separately; dispatching keydown in jsdom
  // cannot synthesize the browser's Escape -> cancel default action.
  fireEvent(native, new Event('cancel', { cancelable: true }))
  expect(document.querySelector('dialog.byok-dialog')).toBeNull()
  expect(ship).toBeInTheDocument()
  screen.getByRole('button', { name: 'Outside' }).focus()
  expect(shipButton).toHaveFocus()
  expect(key(shipButton, 'Tab').defaultPrevented).toBe(true)
  expect(key(shipButton, 'Escape').defaultPrevented).toBe(true)
  expect(shipClose).toHaveBeenCalledOnce()
  expect(ship).not.toBeInTheDocument()
})

it('keeps native BYOK keyboard handling unchanged without a managed dialog', async () => {
  render(<ActualHost shipInitially={false} nativeInitially />)
  const native = await nativeDialog()
  const button = within(native).getByRole('button')
  expect(button).toHaveFocus()
  expect(key(button, 'Tab').defaultPrevented).toBe(false)
  expect(key(button, 'Escape').defaultPrevented).toBe(false)
  fireEvent(native, new Event('cancel', { cancelable: true }))
  expect(document.querySelector('dialog.byok-dialog')).toBeNull()
})

it('does not steal native BYOK focus when the underlying ship mounts or unmounts', async () => {
  render(<ActualHost shipInitially={false} nativeInitially />)
  const native = await nativeDialog()
  const button = within(native).getByRole('button')
  fireEvent.click(screen.getByRole('button', { name: 'Toggle ship' }))
  expect(document.querySelector('.hermes-upgrade-overlay')).toBeInTheDocument()
  expect(button).toHaveFocus()
  fireEvent.click(screen.getByRole('button', { name: 'Toggle ship' }))
  expect(document.querySelector('.hermes-upgrade-overlay')).toBeNull()
  expect(button).toHaveFocus()
  expect(key(button, 'Escape').defaultPrevented).toBe(false)
})

it('does not confuse an open nonmodal native dialog with native modal ownership', () => {
  const shipClose = vi.fn()
  render(<ActualHost shipClose={shipClose} />)
  const nonmodal = document.createElement('dialog')
  nonmodal.open = true
  document.body.append(nonmodal)
  try {
    const ship = document.querySelector<HTMLElement>('.hermes-upgrade-overlay')!
    const button = within(ship).getByRole('button')
    expect(key(button, 'Tab').defaultPrevented).toBe(true)
    expect(key(button, 'Escape').defaultPrevented).toBe(true)
    expect(shipClose).toHaveBeenCalledOnce()
  } finally { nonmodal.remove() }
})
