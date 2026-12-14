// @vitest-environment jsdom
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import { getAnalyze, getAnalysisJob, registerAnalysisQuestion } from '../lib/endpoints'
import HermesDashboard from './HermesDashboard'

// Keep the actual Dashboard → LeftRail → ModuleDeck → AnalyzePage → dialog.
// Only transport and unrelated animated/visual branches are stubbed.
vi.mock('../lib/analysisWip', () => ({ ANALYSIS_FORMAL_WIP: false }))
vi.mock('../lib/endpoints', () => ({
  getOverview: vi.fn().mockResolvedValue({ ok: false, error: { code: 'fixture_offline', message: 'fixture' } }),
  getCosts: vi.fn().mockResolvedValue({ ok: true, data: { total_cost_usd: 0 } }),
  getHealth: vi.fn().mockResolvedValue({ ok: true, data: { version: 'fixture' } }),
  getAnalysisFlow: vi.fn().mockResolvedValue({ ok: true, data: { stages: [] } }),
  getAnalysisJourney: vi.fn().mockResolvedValue({ ok: true, data: { jobs: [], dead_letters: [] } }),
  getAnalysisQuestionContext: vi.fn().mockResolvedValue({ ok: true, data: { matches: [], conversation: [] } }),
  getHermesUpgrades: vi.fn().mockResolvedValue({ ok: false }),
  getWhaleSummary: vi.fn().mockResolvedValue({ ok: true, data: null }),
  currentNarrativeLocale: () => 'zh-Hant',
  registerAnalysisQuestion: vi.fn(), getAnalyze: vi.fn(), getAnalysisJob: vi.fn(),
}))
vi.mock('../lib/multiAngleEndpoints', async (original) => ({
  ...await original<typeof import('../lib/multiAngleEndpoints')>(),
  fetchMultiAngleReport: vi.fn().mockResolvedValue({ multi_angle: null }),
}))
vi.mock('../hermes/CurrencyGalaxy', () => ({ default: () => null }))
vi.mock('../hermes/StageBar', () => ({ default: () => null }))
vi.mock('../components/AgentCoreStatusBadge', () => ({ default: () => null }))
vi.mock('../hermes/FpsMeter', () => ({ default: () => null }))
vi.mock('../hermes/useAdaptiveQuality', () => ({ useAdaptiveQuality: () => ({ fps: 60, quality: 'high', measuring: false }) }))

function Location() { return <output aria-label="fixture location">{useLocation().search}</output> }
function tree(tick = 0) {
  return <MemoryRouter initialEntries={['/?qa=1&coin=BTC']}><HermesI18nProvider>
    <HermesDashboard /><Location /><output aria-label="fixture unrelated render">{tick}</output>
  </HermesI18nProvider></MemoryRouter>
}

let focusedDisableEvents: number
beforeEach(() => {
  vi.useRealTimers()
  vi.clearAllMocks()
  sessionStorage.clear()
  document.cookie = 'diandian_onboarding_done=1; path=/'
  document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
  document.cookie = 'trustforge_hermes_experience=beginner; path=/'
  document.cookie = 'trustforge_hermes_reduced_motion=on; path=/'
  vi.stubGlobal('matchMedia', vi.fn((query: string) => ({ matches: query.includes('prefers-reduced-motion'), addEventListener: vi.fn(), removeEventListener: vi.fn() })))
  vi.stubGlobal('fetch', vi.fn(async () => ({ status: 503, json: async () => ({ ok: false, error: { code: 'fixture_offline', message: 'fixture' } }) })))
  focusedDisableEvents = 0
  // JSDOM retains focus when disabling a focused button. Model the browser's
  // blur boundary explicitly; this is a deterministic contract test, not a
  // claim to reproduce Chrome's timing/AX implementation or native geometry.
  const setAttribute = Element.prototype.setAttribute
  vi.spyOn(Element.prototype, 'setAttribute').mockImplementation(function (this: Element, name, value) {
    const focused = document.activeElement === this
    setAttribute.call(this, name, value)
    if (name === 'disabled' && focused && this instanceof HTMLButtonElement) {
      focusedDisableEvents += 1
      this.blur()
    }
  })
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('WP13 real home formal-confirm return focus', () => {
  it.each([
    ['button', 'Escape'], ['button', 'cancel'], ['button', 'backdrop'],
    ['textarea', 'Escape'], ['textarea', 'cancel'], ['textarea', 'backdrop'],
  ] as const)('returns to the same %s opener after %s; no formal API call', async (entry, dismissal) => {
    const view = render(tree())
    const textarea = screen.getByLabelText('交付 Hermes 的任務')
    fireEvent.change(textarea, { target: { value: 'Synthetic focus-only question' } })
    const opener = entry === 'button' ? screen.getByRole('button', { name: '立即重新分析' }) : textarea
    opener.focus()
    if (entry === 'button') {
      // Native buttons turn Enter into click; JSDOM keydown alone does not.
      fireEvent.keyDown(opener, { key: 'Enter' })
      fireEvent.click(opener)
    } else fireEvent.keyDown(opener, { key: 'Enter' })
    const dialog = await screen.findByRole('dialog', { name: '確認正式分析執行' })
    expect(screen.getByRole('button', { name: '確認執行' })).toHaveFocus()
    expect(dialog).toHaveTextContent('正式執行僅一次，送出後無法撤回。')
    expect(dialog).toHaveTextContent(/未提供本次執行的單次報價/)
    if (entry === 'button') expect(focusedDisableEvents).toBeGreaterThan(0)
    await act(async () => { view.rerender(tree(1)); await Promise.resolve() })
    expect(opener.isConnected).toBe(true)
    expect(opener).toBeEnabled()
    expect(screen.getByLabelText('fixture location')).toHaveTextContent('workspace=analyze')
    if (dismissal === 'Escape') fireEvent.keyDown(document, { key: 'Escape' })
    else if (dismissal === 'cancel') fireEvent.click(screen.getByRole('button', { name: '取消' }))
    else fireEvent.click(screen.getByRole('dialog'))
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener.isConnected).toBe(true)
    expect(view.container.contains(opener)).toBe(true)
    expect(opener).toBeEnabled()
    const params = new URLSearchParams(screen.getByLabelText('fixture location').textContent!)
    expect(params.get('coin')).toBe('BTC')
    expect(params.get('workspace')).toBe('analyze')
    expect(params.has('q')).toBe(false) // Existing cancel-without-job contract.
    expect(registerAnalysisQuestion).not.toHaveBeenCalled()
    expect(getAnalyze).not.toHaveBeenCalled()
    expect(getAnalysisJob).not.toHaveBeenCalled()
  })
})
