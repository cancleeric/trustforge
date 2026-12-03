// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { HermesI18nProvider } from './hermesI18n'
import HermesLeftRail from './HermesLeftRail'

beforeEach(() => {
  Object.defineProperty(window, 'matchMedia', { configurable: true, value: vi.fn().mockReturnValue({ matches: false }) })
})

describe('#823 Hermes task question picker', () => {
  it('fills the existing textarea once and never submits', () => {
    const onQuery = vi.fn()
    const onPickCompetitionQuestion = vi.fn()
    const onSubmit = vi.fn()
    render(
      <MemoryRouter>
        <HermesI18nProvider>
          <HermesLeftRail
            hermesMessage=""
            hasOrder={false}
            focus="risk"
            coin="BTC"
            query=""
            submitLabel="送出"
            onQuery={onQuery}
            onPickCompetitionQuestion={onPickCompetitionQuestion}
            onSubmit={onSubmit}
            random={() => 0}
          />
        </HermesI18nProvider>
      </MemoryRouter>,
    )

    const picker = screen.getByRole('button', { name: '隨機競賽題目' })
    expect(picker).toHaveAttribute('aria-describedby', 'hermes-question-picker-hint')
    fireEvent.keyDown(picker, { key: 'Enter' })
    fireEvent.click(picker)

    expect(onPickCompetitionQuestion).toHaveBeenCalledTimes(1)
    expect(onPickCompetitionQuestion).toHaveBeenCalledWith(expect.stringMatching(/^請分析 BTC：/))
    expect(onQuery).not.toHaveBeenCalled()
    expect(onSubmit).not.toHaveBeenCalled()
    expect(screen.getByLabelText('交付 Hermes 的任務').tagName).toBe('TEXTAREA')
  })
})

describe('#1355 project goals modal', () => {
  function renderRail() {
    render(
      <MemoryRouter>
        <HermesI18nProvider>
          <HermesLeftRail
            hermesMessage=""
            hasOrder={false}
            focus="risk"
            coin="BTC"
            query=""
            submitLabel="送出"
            onQuery={vi.fn()}
            onSubmit={vi.fn()}
          />
        </HermesI18nProvider>
      </MemoryRouter>,
    )
  }

  it('opens over the dashboard and closes with the close button', () => {
    renderRail()

    fireEvent.click(screen.getByRole('button', { name: '🎯 專案目標' }))
    expect(screen.getByRole('dialog', { name: '專案目標' })).toBeInTheDocument()
    expect(screen.getByText('🎯 TrustForge 專案目標')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '關閉專案目標' }))
    expect(screen.queryByRole('dialog', { name: '專案目標' })).not.toBeInTheDocument()
  })

  it('closes when Escape is pressed', () => {
    renderRail()
    const trigger = screen.getByRole('button', { name: '🎯 專案目標' })
    fireEvent.click(trigger)

    fireEvent.keyDown(window, { key: 'Escape' })

    expect(screen.queryByRole('dialog', { name: '專案目標' })).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
  })

  it('keeps keyboard focus inside the modal and restores it after close', () => {
    renderRail()
    const trigger = screen.getByRole('button', { name: '🎯 專案目標' })
    fireEvent.click(trigger)
    const close = screen.getByRole('button', { name: '關閉專案目標' })
    expect(close).toHaveFocus()

    fireEvent.keyDown(window, { key: 'Tab' })
    expect(close).toHaveFocus()
    fireEvent.keyDown(window, { key: 'Tab', shiftKey: true })
    expect(close).toHaveFocus()

    fireEvent.click(close)
    expect(trigger).toHaveFocus()
  })
})


describe('#938 workspace navigation contract', () => {
  it.each(['analyze', 'compare', 'history', 'status', 'costs'] as const)('marks %s as the only current module without submitting', (activeModule) => {
    const onModuleSelect = vi.fn()
    const onSubmit = vi.fn()
    const { container } = render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={onSubmit} activeModule={activeModule} onModuleSelect={onModuleSelect} /></HermesI18nProvider></MemoryRouter>)
    const current = container.querySelectorAll('[aria-current="page"]')
    expect(current).toHaveLength(1)
    fireEvent.click(current[0])
    expect(onModuleSelect).toHaveBeenCalledWith(activeModule)
    expect(onSubmit).not.toHaveBeenCalled()
    expect(container.querySelectorAll('[data-nav-group="monitoring"]')).toHaveLength(2)
  })
})


it('#947 exposes navigation disclosure and closes on Escape', () => {
  vi.mocked(window.matchMedia).mockReturnValue({ matches: true } as MediaQueryList)
  const { container } = render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={vi.fn()} /></HermesI18nProvider></MemoryRouter>)
  const trigger = container.querySelector('.hermes-mobile-nav-toggle')!
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  fireEvent.click(trigger)
  expect(trigger).toHaveAttribute('aria-expanded', 'true')
  const nav = container.querySelector('#hermes-workspace-navigation')!
  expect(nav.classList.contains('is-open')).toBe(true)
  ;(trigger as HTMLElement).focus()
  fireEvent.keyDown(trigger, { key: 'Escape' })
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(nav.classList.contains('is-open')).toBe(false)
  expect(document.activeElement).toBe(trigger)
  fireEvent.click(trigger)
  const item = nav.querySelector('button')!
  item.focus()
  fireEvent.keyDown(item, { key: 'Escape' })
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(document.activeElement).toBe(trigger)
})


it('#947 keeps a null-relatedTarget pointer transition actionable and closes for overlays', () => {
  const onModuleSelect = vi.fn()
  const onToggleShip = vi.fn()
  const { container } = render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={vi.fn()} onModuleSelect={onModuleSelect} onToggleShip={onToggleShip} /></HermesI18nProvider></MemoryRouter>)
  const trigger = container.querySelector('.hermes-mobile-nav-toggle')!
  const nav = container.querySelector('#hermes-workspace-navigation')!
  fireEvent.click(trigger)
  fireEvent.blur(trigger, { relatedTarget: null })
  expect(trigger).toHaveAttribute('aria-expanded', 'true')
  fireEvent.click(nav.querySelectorAll('button')[1])
  expect(onModuleSelect).toHaveBeenCalledWith('analyze')
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  fireEvent.click(trigger)
  fireEvent.click(container.querySelector('.hermes-ship-toggle')!)
  expect(onToggleShip).toHaveBeenCalledOnce()
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  fireEvent.click(trigger)
  fireEvent.pointerDown(document.body)
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
})
