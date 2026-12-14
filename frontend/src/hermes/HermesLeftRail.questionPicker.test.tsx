// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { HermesI18nProvider } from './hermesI18n'
import HermesLeftRail from './HermesLeftRail'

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


it.each([
  { locale: 'zh-TW', monitoring: '監控', secondary: '次要工具與設定' },
  { locale: 'en', monitoring: 'Monitoring', secondary: 'Tools and settings' },
])('#938 preserves workspace purpose while exposing tiers in $locale', ({ locale, monitoring, secondary }) => {
  const previous = document.cookie.split('; ').find((item) => item.startsWith('trustforge_hermes_locale='))?.split('=')[1]
  document.cookie = `trustforge_hermes_locale=${locale}; path=/`
  try {
    const { container } = render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={vi.fn()} /></HermesI18nProvider></MemoryRouter>)
    const controls = container.querySelectorAll('button[data-nav-group="monitoring"]')
    expect(controls).toHaveLength(2)
    for (const control of controls) expect(control).toHaveAccessibleDescription(new RegExp('^' + monitoring))
    const purpose = container.querySelector('#home-nav-description-status')!.textContent!
    expect(controls[0]).toHaveAccessibleDescription(new RegExp(purpose))
    expect(container.querySelector('button[data-nav-group="secondary"]')).toHaveAccessibleDescription(secondary)
    const motionHint = container.querySelector('#home-nav-motion-hint')!
    const motion = container.querySelector('button[aria-describedby~="home-nav-motion-hint"]')!
    expect(motion).toHaveAccessibleDescription(`${secondary} ${motionHint.textContent}`)
    expect(motion).toHaveAttribute('aria-pressed', 'false')
  } finally {
    document.cookie = previous ? `trustforge_hermes_locale=${previous}; path=/` : 'trustforge_hermes_locale=; path=/; max-age=0'
  }
})

it.each([
  { locale: 'zh-TW', name: '雙幣比較', purpose: '並排查看兩個幣種各自的分析與證據' },
  { locale: 'en', name: 'Two-coin comparison', purpose: 'View independent analysis and evidence for two coins side by side' },
])('WP06 gives the comparison one named control and preserves disclosure in $locale', ({ locale, name, purpose }) => {
  document.cookie = `trustforge_hermes_locale=${locale}; path=/`
  const onModuleSelect = vi.fn()
  const onSubmit = vi.fn()
  const onHome = vi.fn()
  try {
    const { container } = render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={onSubmit} onModuleSelect={onModuleSelect} onHome={onHome} /></HermesI18nProvider></MemoryRouter>)
    expect(container.querySelectorAll('[aria-current="page"]')).toHaveLength(1)
    const trigger = container.querySelector<HTMLButtonElement>('[aria-controls="home-navigation"]')!
    const compare = screen.getByRole('button', { name })
    expect(screen.getAllByRole('button', { name })).toHaveLength(1)
    expect(compare).toHaveAccessibleDescription(new RegExp(purpose))
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    fireEvent.click(trigger)
    compare.focus()
    fireEvent.keyDown(compare, { key: 'Escape' })
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    expect(trigger).toHaveFocus()
    fireEvent.click(trigger)
    fireEvent.click(compare)
    expect(trigger).toHaveAttribute('aria-expanded', 'false')
    expect(trigger).toHaveFocus()
    expect(onModuleSelect).toHaveBeenCalledExactlyOnceWith('compare')
    expect(onSubmit).not.toHaveBeenCalled()
    expect(onHome).not.toHaveBeenCalled()
  } finally {
    document.cookie = 'trustforge_hermes_locale=; path=/; max-age=0'
  }
})

it.each([
  { locale: 'zh-TW', name: 'LLM 解讀', boundary: /自己的金鑰.*自付供應商費用.*獨立解讀.*不更新正式分析或信任分數/ },
  { locale: 'en', name: 'LLM interpretation', boundary: /your own key.*pay your provider.*independent interpretation only.*Formal analysis and trust scores stay unchanged/ },
])('WP09 exposes user-key interpretation as a separate action in $locale', ({ locale, name, boundary }) => {
  const previous = document.cookie.split('; ').find(item => item.startsWith('trustforge_hermes_locale='))?.split('=')[1]
  document.cookie = 'trustforge_hermes_locale=' + locale + '; path=/'
  const onByok = vi.fn()
  const onSubmit = vi.fn()
  const onModuleSelect = vi.fn()
  try {
    render(<MemoryRouter><HermesI18nProvider><HermesLeftRail hermesMessage="" hasOrder={false} focus="risk" coin="BTC" query="" submitLabel="送出" onQuery={vi.fn()} onSubmit={onSubmit} onModuleSelect={onModuleSelect} onByok={onByok} /></HermesI18nProvider></MemoryRouter>)
    const trigger = screen.getByRole('button', { name })
    expect(trigger).toHaveAccessibleDescription(boundary)
    expect(trigger).toHaveAttribute('aria-haspopup', 'dialog')
    expect(screen.getByText(boundary)).toBeInTheDocument()
    fireEvent.click(trigger)
    expect(onByok).toHaveBeenCalledTimes(1)
    expect(onSubmit).not.toHaveBeenCalled()
    expect(onModuleSelect).not.toHaveBeenCalled()
  } finally {
    document.cookie = previous ? 'trustforge_hermes_locale=' + previous + '; path=/' : 'trustforge_hermes_locale=; path=/; max-age=0'
  }
})
