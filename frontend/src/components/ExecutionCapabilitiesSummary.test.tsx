// @vitest-environment jsdom
import { fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { HermesI18nProvider, useHermesI18n } from '../hermes/hermesI18n'
import { currentCapabilities, renderingCapabilities } from '../test-fixtures/executionCapabilities'
import ExecutionCapabilitiesSummary from './ExecutionCapabilitiesSummary'

afterEach(() => { document.cookie = 'trustforge_hermes_locale=zh-TW; Path=/' })

function LanguageSwitch() {
  const { setLocale } = useHermesI18n()
  return <button onClick={() => setLocale('en')}>English</button>
}

describe('per-report analysis-mode summary', () => {
  it('shows current producer unknown actual states separately from the requested model mode', () => {
    render(<ExecutionCapabilitiesSummary value={currentCapabilities()} execution={{ run_id: 'execution-btc' }} />)
    const summary = screen.getByRole('region', { name: '本報告的分析方式' })
    for (const name of ['data', 'extraction', 'stance', 'narration']) {
      expect(within(summary).getByTestId(`capability-${name}`)).toHaveTextContent('未知')
    }
    expect(summary).toHaveTextContent('送出時的請求（不代表實際執行）')
    expect(summary).toHaveTextContent('敘事請求：模型敘事（Bedrock）')
    expect(summary).toHaveTextContent('尚無足夠的結果採用記錄')
    expect(summary).toHaveTextContent('個人金鑰的獨立解讀另列')
  })

  it('renders positive UI contract fixtures without treating an observed call as adoption', () => {
    // Current WP10 does not produce these positive statuses.
    const fixture = renderingCapabilities()
    fixture.extraction = { status: 'unknown', model_invoked: true }
    fixture.narration = { status: 'mixed', model_invoked: false }
    render(<ExecutionCapabilitiesSummary value={fixture} />)
    expect(screen.getByTestId('capability-data')).toHaveTextContent('快取資料')
    expect(screen.getByTestId('capability-extraction')).toHaveTextContent('未知')
    expect(screen.getByTestId('capability-stance')).toHaveTextContent('重用既有結果')
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('混合處理')
    const disclosure = screen.getByText('查看模型呼叫記錄')
    disclosure.focus()
    expect(disclosure).toHaveFocus()
    fireEvent.click(disclosure)
    expect(disclosure.closest('details')).toHaveAttribute('open')
    expect(screen.getByText('主張抽取：記錄到模型呼叫')).toBeInTheDocument()
    expect(screen.getByText('報告敘事：記錄為未呼叫模型')).toBeInTheDocument()
    expect(screen.getByText(/觀察到呼叫不代表結果已採用或成功/)).toBeInTheDocument()
  })

  it('uses fixed copy for unsupported metadata/reasons and never renders arbitrary payload text', () => {
    const fixture = { ...renderingCapabilities(), reason_codes: ['<b>canary-private</b>'] }
    const { rerender } = render(<ExecutionCapabilitiesSummary value={fixture} />)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(screen.getByText(/無法辨識的原因/)).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('canary-private')
    rerender(<ExecutionCapabilitiesSummary value={{ ...fixture, schema_version: 99 }} />)
    expect(screen.getByTestId('capability-notice')).toHaveTextContent('無法辨識')
    rerender(<ExecutionCapabilitiesSummary />)
    expect(screen.getByTestId('capability-notice')).toHaveTextContent('未提供可用的分析方式記錄')
    expect(screen.getByTestId('capability-extraction')).toHaveTextContent('未知')
  })

  it('derives each render from the displayed response and does not retain prior model status', () => {
    const first = renderingCapabilities('execution-a')
    const { rerender } = render(<ExecutionCapabilitiesSummary value={first} execution={{ run_id: 'execution-a' }} />)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('模型處理')
    rerender(<ExecutionCapabilitiesSummary value={currentCapabilities('execution-b')} execution={{ run_id: 'execution-b' }} />)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    rerender(<ExecutionCapabilitiesSummary value={first} execution={{ run_id: 'execution-a' }} />)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('模型處理')
    rerender(<ExecutionCapabilitiesSummary value={first} execution={{ run_id: 'execution-other' }} />)
    expect(screen.getByTestId('capability-narration')).toHaveTextContent('未知')
    expect(screen.getByTestId('capability-notice')).toHaveTextContent('執行引用與這份回應不一致')
  })

  it('updates fixed labels when the actual locale context changes', () => {
    render(<HermesI18nProvider><LanguageSwitch /><ExecutionCapabilitiesSummary value={currentCapabilities()} /></HermesI18nProvider>)
    fireEvent.click(screen.getByRole('button', { name: 'English' }))
    expect(screen.getByRole('region', { name: 'How this report was analyzed' })).toBeInTheDocument()
    expect(screen.getByTestId('capability-stance')).toHaveTextContent('Unknown')
    expect(screen.getByText('Requested at submission (not actual execution)')).toBeInTheDocument()
    expect(screen.getByText(/Personal-key interpretation stays separate/)).toBeInTheDocument()
  })
})
