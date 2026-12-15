// @vitest-environment jsdom
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { beforeEach, afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { useEffect } from 'react'
import type { BridgeHologramData } from '../components/BridgeHologramContext'
import { HermesI18nProvider } from '../hermes/hermesI18n'
import HermesDashboard from './HermesDashboard'

const fixture = vi.hoisted(() => ({ telemetry: null as BridgeHologramData | null }))

vi.mock('../lib/endpoints', () => ({
  getOverview: vi.fn().mockResolvedValue({ ok: false, error: { message: 'offline' } }),
  getCosts: vi.fn().mockResolvedValue({ ok: true, data: { total_cost_usd: 0 } }),
  getHealth: vi.fn().mockResolvedValue({ ok: true, data: { version: 'test' } }),
  getAnalysisFlow: vi.fn().mockResolvedValue({ ok: true, data: { stages: [] } }),
  getAnalysisJourney: vi.fn().mockResolvedValue({ ok: true, data: { jobs: [], dead_letters: [] } }),
  getAnalysisQuestionContext: vi.fn().mockResolvedValue({ ok: true, data: { matches: [], conversation: [] } }),
  getHermesUpgrades: vi.fn().mockResolvedValue({ ok: false }),
  getWhaleSummary: vi.fn().mockResolvedValue({ ok: true, data: null }),
}))
vi.mock('../hermes/HermesTopBar', () => ({ default: () => null }))
vi.mock('../hermes/HermesHeroTagline', () => ({ default: () => null }))
vi.mock('../hermes/CurrencyGalaxy', () => ({ default: ({ focusPulse }: { focusPulse: boolean }) => <output data-testid="focus-pulse">{String(focusPulse)}</output> }))
vi.mock('../hermes/HermesModuleDeck', () => ({ default: function MockModuleDeck({ onTelemetry }: { onTelemetry: (value: BridgeHologramData | null) => void }) {
  useEffect(() => { onTelemetry(fixture.telemetry); return () => onTelemetry(null) }, [onTelemetry])
  return <div data-testid="workspace" />
} }))
vi.mock('../hermes/StageBar', () => ({ default: () => null }))
vi.mock('../hermes/HermesMobileDivergenceEntry', () => ({ default: () => null }))
vi.mock('../components/TrainingStatusCard', () => ({ default: () => null }))
vi.mock('../components/AgentCoreStatusBadge', () => ({ default: () => null }))
vi.mock('../hermes/HermesFirstRun', () => ({ default: () => <div data-testid="first-run-gate" /> }))
vi.mock('../hermes/FpsMeter', () => ({ default: () => null }))
vi.mock('../hermes/useAdaptiveQuality', () => ({ useAdaptiveQuality: () => ({ fps: 60, quality: 'high', measuring: false }) }))

const realTelemetry = {
  primaryLabel: 'BTC', trustScore: 0.73,
  componentScores: { reputation: 0.61, corroboration: null, recency: 0.82, resistance: 0 },
  analysis: {
    report: { coin: 'BTC', question: 'Original report question', market_judgment: 'Real report conclusion',
      generated_at: '2026-12-14T01:00:00Z', confidence: 0.73, calibrated_confidence: 0.23, decision_state: 'abstain',
      key_basis: [{ claim: 'Real report reason' }], facts: [], inferences: [], limits: ['Real report limit'],
      could_flip: [], contrarian: [], cross_source_signal: null },
    execution: { run_id: 'real-run-73' },
  },
} as unknown as BridgeHologramData
function Location() { return <output aria-label="location">{useLocation().search}</output> }
function mount(path = '/?qa=1&coin=BTC&type=hypothesis&q=Free%20question&mode=catalyst') {
  return render(<MemoryRouter initialEntries={[path]}><HermesI18nProvider><HermesDashboard /><Location /></HermesI18nProvider></MemoryRouter>)
}
beforeEach(() => {
  vi.useFakeTimers()
  fixture.telemetry = realTelemetry
  document.cookie = 'diandian_onboarding_done=1; path=/'
  document.cookie = 'trustforge_hermes_locale=zh-TW; path=/'
  document.cookie = 'trustforge_hermes_experience=beginner; path=/'
  document.cookie = 'trustforge_hermes_reduced_motion=; Max-Age=0; path=/'
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({ ok: false }) })))
  vi.stubGlobal('matchMedia', vi.fn((query: string) => ({ matches: query.includes('prefers-reduced-motion'), addEventListener: vi.fn(), removeEventListener: vi.fn() })))
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('WP04 home primary task wiring', () => {
  it('opens directly to the task for a fresh profile and keeps help and Diandian manual', async () => {
    document.cookie = 'diandian_onboarding_done=; Max-Age=0; path=/'
    document.cookie = 'trustforge_hermes_onboarding_v1=; Max-Age=0; path=/'
    mount('/?coin=BTC')
    await act(async () => { await vi.advanceTimersByTimeAsync(1800) })
    expect(screen.getByRole('textbox')).toBeInTheDocument()
    expect(screen.queryByTestId('first-run-gate')).toBeNull()
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '點點助手' }))
    expect(screen.getByRole('dialog', { name: '點點導覽' })).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '開啟新手說明' }))
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.queryByTestId('workspace')).toBeNull()
  })
  it('keeps a single free-text task and visible text submit; coin selection preserves URL question/type/mode', async () => {
    mount()
    expect(screen.getAllByRole('textbox')).toHaveLength(1)
    expect(screen.getByRole('button', { name: /立即重新分析/ })).toHaveTextContent('立即重新分析')
    fireEvent.change(screen.getByRole('combobox', { name: '目前幣種' }), { target: { value: 'ETH' } })
    const params = new URLSearchParams(screen.getByLabelText('location').textContent!)
    expect([params.get('coin'), params.get('q'), params.get('type'), params.get('mode')]).toEqual(['ETH', 'Free question', 'hypothesis', 'catalyst'])
    expect(screen.getByRole('textbox')).toHaveValue('Free question')
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'An edited draft' } })
    fireEvent.change(screen.getByRole('combobox', { name: '目前幣種' }), { target: { value: 'SOL' } })
    expect(screen.getByRole('textbox')).toHaveValue('An edited draft')
    expect(screen.getByText('已選中 SOL')).toBeInTheDocument()
    expect(screen.queryByTestId('workspace')).toBeNull()
    await act(async () => { await Promise.resolve() })
  })
  it('keeps examples and similar history beside the same composer and only fills on selection', async () => {
    const view = mount()
    const task = view.container.querySelector('.hermes-rail-chat')!
    const intent = within(task as HTMLElement).getByText('我想做什麼？')
    fireEvent.click(intent)
    fireEvent.click(screen.getByRole('button', { name: /這個幣現在可信嗎/ }))
    expect(screen.getByRole('textbox')).not.toHaveValue('Free question')
    expect(screen.queryByTestId('workspace')).toBeNull()
    expect(screen.getByLabelText('location')).toHaveTextContent('q=Free%20question')
    await act(async () => { await vi.advanceTimersByTimeAsync(300) })
    expect(task.querySelector('.hermes-task-helpers')).toHaveTextContent('相似歷史')
    expect(task).toHaveTextContent('歷史參考 · 非本次 Evidence，不參與信任評分')
  })
  it('retains a viewed report on home, shares the exact run with advanced mode, and never leaks it to another coin', async () => {
    mount('/?qa=1&coin=BTC&workspace=analyze')
    await act(async () => { await Promise.resolve() })
    expect(screen.queryByTestId('score-context')).toBeNull() // Embedded report owns its context; rail must not duplicate it.
    fireEvent.click(screen.getByRole('button', { name: 'HERMES 主頁' }))
    expect(screen.getByTestId('right-rail-trust-panel').parentElement).toContainElement(screen.getAllByTestId('score-context').find(element => !element.closest('.hermes-report-summary'))!)
    const summary = screen.getByRole('region', { name: '最近查看的報告' })
    expect(summary).toHaveTextContent('Real report conclusion')
    expect(summary).toHaveTextContent('Real report reason')
    expect(summary).toHaveTextContent('Real report limit')
    expect(summary).toHaveTextContent('Original report question')
    expect(summary).toHaveTextContent('real-run-73')
    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('73')
    expect(document.querySelector('.hermes-score-provenance')).toHaveTextContent('real-run-73')
    expect(document.querySelector('.hermes-score-breakdown')).not.toHaveAttribute('open')
    fireEvent.click(screen.getByRole('button', { name: /新手模式/ }))
    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('73')
    expect(document.querySelector('.hermes-score-breakdown')).toHaveAttribute('open')
    expect(screen.queryByTestId('right-rail-component-corroboration')).toBeNull()
    expect(screen.getByTestId('right-rail-component-reputation')).toHaveTextContent('61')
    expect(screen.getByTestId('right-rail-component-manipulation-resistance')).toHaveTextContent('0')
    expect(document.querySelector('.hermes-score-breakdown')).toHaveTextContent('交叉佐證: 未提供')
    expect(screen.getByText(/各子分數各自為 0–100/)).toBeInTheDocument()
    fireEvent.change(screen.getByRole('combobox', { name: '目前幣種' }), { target: { value: 'ETH' } })
    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('—')
    expect(screen.queryByText('Real report conclusion')).toBeNull()
    expect(screen.getByRole('button', { name: /跨來源分歧：尚無即時快照，不顯示信任分/ })).toBeDisabled()
  })
  it('does not animate score numbers, pulse focus, or scroll the transcript in reduced motion', async () => {
    const intervals = vi.spyOn(globalThis, 'setInterval')
    const view = mount()
    await act(async () => { await Promise.resolve() })
    fireEvent.change(screen.getByRole('combobox', { name: '目前幣種' }), { target: { value: 'ETH' } })
    expect(intervals.mock.calls.some(([, delay]) => delay === 25 || delay === 18)).toBe(false)
    expect(screen.getByTestId('focus-pulse')).toHaveTextContent('false')
    const transcript = view.container.querySelector('[aria-label="Hermes 最新回覆"]') ?? view.container.querySelector('.hermes-task-conversation [aria-label]')!
    expect(transcript.scrollTop).toBe(0)
    await act(async () => { await Promise.resolve() })
  })
  it('stops existing number/typewriter intervals when manual reduced motion is enabled', async () => {
    document.cookie = 'trustforge_hermes_reduced_motion=off; path=/'
    const intervals = vi.spyOn(globalThis, 'setInterval')
    const cleared = vi.spyOn(globalThis, 'clearInterval')
    mount()
    await act(async () => { await Promise.resolve() })
    const animatedIds = intervals.mock.calls.flatMap(([, delay], index) => delay === 25 || delay === 18 ? [intervals.mock.results[index].value] : [])
    expect(animatedIds.length).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: '動態' }))
    expect(document.documentElement).toHaveAttribute('data-reduced-motion')
    expect(animatedIds.every(id => cleared.mock.calls.some(([clearedId]) => clearedId === id))).toBe(true)
    intervals.mockClear()
    fireEvent.change(screen.getByRole('combobox', { name: '目前幣種' }), { target: { value: 'SOL' } })
    expect(intervals.mock.calls.some(([, delay]) => delay === 25 || delay === 18)).toBe(false)
    await act(async () => { await Promise.resolve() })
  })
  it('keeps the home mobile composer visible while leaving the workspace mobile composer rule intact (CSS source contract only)', () => {
    const css = readFileSync(path.join(__dirname, '../hermes/hermes.css'), 'utf8')
    expect(css).toMatch(/\.hermes-dashboard\.is-home-task \.hermes-rail-chat\s*\{\s*display: flex !important;/)
    expect(css).toContain('.hermes-dashboard.is-home-task .hermes-galaxy-canvas.is-auxiliary { display: block; }')
    expect(css).toContain('@media (min-width:561px)')
    expect(css).toContain('.hermes-frame .hidden-when-left-rail-visible')
  })
})

describe('HUD score provenance', () => {
  it('labels a history snapshot and does not reuse overview components', async () => {
    fixture.telemetry = { primaryLabel: 'BTC', trustScore: 0.59, trustScoreSource: 'history-snapshot' }
    mount('/?qa=1&coin=BTC&workspace=history')
    await act(async () => { await Promise.resolve() })

    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('59')
    expect(document.querySelector('.hermes-score-provenance')).toHaveTextContent('歷史快照信任分')
    expect(screen.queryByTestId('right-rail-component-reputation')).toBeNull()
    expect(document.querySelector('.hermes-score-breakdown')).not.toHaveTextContent('總覽代理值')
    expect(document.querySelector('.hermes-score-breakdown')).toHaveTextContent('未提供')
  })

  it('labels comparison report trust score separately from calibrated confidence', async () => {
    fixture.telemetry = {
      primaryLabel: 'BTC', trustScore: 0.64, trustScoreSource: 'compare-report',
      componentScores: { reputation: 0.5, corroboration: null, recency: 0.7, resistance: null },
    }
    mount('/?qa=1&coin=BTC&workspace=compare')
    await act(async () => { await Promise.resolve() })

    expect(screen.getByTestId('right-rail-score')).toHaveTextContent('64')
    expect(document.querySelector('.hermes-score-provenance')).toHaveTextContent('比較報告 A 的信任分')
    expect(screen.getByTestId('right-rail-component-reputation')).toHaveTextContent('50')
  })
})
