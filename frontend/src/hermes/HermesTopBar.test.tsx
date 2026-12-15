// @vitest-environment jsdom

import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, vi } from 'vitest'
import HermesTopBar from './HermesTopBar'
import { HermesI18nProvider } from './hermesI18n'

function renderTopBar() {
  return render(
    <MemoryRouter>
      <HermesI18nProvider>
        <HermesTopBar
          version="v0.test"
          costLedger={1.25}
          trackedCount={5}
          tierCounts={{ healthy: 0, moderate: 5, danger: 0 }}
          uplinkLatency="2.4s"
          serviceMonitor={{ OVERVIEW: 'ok' }}
        />
      </HermesI18nProvider>
    </MemoryRouter>,
  )
}

describe('HermesTopBar', () => {
  it('shows identity and cost as display-only text', () => {
    renderTopBar()
    expect(screen.getByText('v0.test · unversioned')).toBeInTheDocument()
    expect(screen.getByText('$1.2500')).toBeInTheDocument()
  })

  // N70（CEO：「能按的都移到左邊欄」）：頂欄只剩顯示。這裡的負向控制是這幾顆
  // 導覽鈕——它們原本就在頂欄，改動前這個 expect 會抓到而 fail，所以能分辨
  // 「真的搬走了」與「測試根本沒抓到東西」。
  it('has no navigation or mode controls left in the top bar', () => {
    renderTopBar()
    for (const name of ['HERMES 主頁', '分析', '比較', '歷史趨勢', '來源狀態', '成本']) {
      expect(screen.queryByRole('button', { name })).toBeNull()
    }
    // N72（CEO：「中文 英文 放右上，不要拿到左邊很怪」）：語言切換是 N70
    // 「頂欄只留狀態」的明示例外——它是全域偏好而不是分析功能，慣例位置
    // 就在右上角。除了它與遙測膠囊，頂欄不該有第三顆按鈕。
    expect(screen.getByRole('button', { name: '切換語言' })).toBeInTheDocument()
    expect(screen.getAllByRole('button')).toHaveLength(2)
  })

  // N70（CEO：「狀態…放上方 做顯示 BAR 點了會打開」）
  it('keeps market telemetry collapsed until the chip is clicked', () => {
    renderTopBar()
    const chip = screen.getByRole('button', { expanded: false })
    expect(screen.queryByRole('group', { name: '市場遙測' })).toBeNull()
    chip.focus()
    fireEvent.click(chip)
    const panel = screen.getByRole('group', { name: '市場遙測' })
    expect(panel).toBeInTheDocument()
    expect(panel).toHaveTextContent('2.4s')
    expect(panel).toHaveTextContent('v0.test · unversioned')
    expect(screen.queryByText(/HERMES：運作中/)).toBeNull()
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: '市場遙測' })).toBeNull()
    expect(chip).toHaveFocus()
  })

  it('shows unavailable latency instead of a fabricated measured value', () => {
    render(
      <MemoryRouter>
        <HermesI18nProvider>
          <HermesTopBar version="v0.test" />
        </HermesI18nProvider>
      </MemoryRouter>,
    )
    fireEvent.click(screen.getByRole('button', { name: '市場遙測' }))
    const panel = screen.getByRole('group', { name: '市場遙測' })
    expect(panel).not.toHaveTextContent('2.4s')
    expect(within(panel).getByText('連線延遲').parentElement).toHaveTextContent('—')
  })

  it('uses the injected bundle SHA and never fabricates a dev build label', async () => {
    vi.stubEnv('VITE_BUNDLE_GIT_SHA', 'abc1234def5678')
    vi.resetModules()
    const { default: FreshTopBar } = await import('./HermesTopBar')
    const { HermesI18nProvider: FreshI18n } = await import('./hermesI18n')
    render(
      <MemoryRouter>
        <FreshI18n>
          <FreshTopBar version="v0.test" />
        </FreshI18n>
      </MemoryRouter>,
    )
    expect(screen.getByText('v0.test · abc1234')).toBeInTheDocument()
    vi.unstubAllEnvs()
  })

  it('shows a no-data marker in the collapsed telemetry chip when the overview is empty', () => {
    render(
      <MemoryRouter>
        <HermesI18nProvider>
          <HermesTopBar version="v0.test" trackedCount={6} hasLiveData={false} />
        </HermesI18nProvider>
      </MemoryRouter>,
    )
    const chip = screen.getByRole('button', { name: /市場遙測/ })
    expect(chip).toHaveAttribute('aria-expanded', 'false')
    expect(within(chip).getByText('無即時資料')).toBeInTheDocument()
  })
})
