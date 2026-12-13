// @vitest-environment jsdom
import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, useNavigate } from 'react-router-dom'

describe('Header 版本徽章', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it('前端 bundle 版本與後端 runtime 版本分開顯示，且 health 不覆蓋前端版本', async () => {
    vi.stubEnv('VITE_FRONTEND_VERSION', 'v0.27.51')
    vi.stubEnv('VITE_BUNDLE_GIT_SHA', 'abc1234def5678')
    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        ok: true,
        data: { status: 'ok', version: 'v0.9.99', uptime_seconds: 12 },
      }),
    }) as unknown as typeof fetch
    vi.resetModules()
    const { default: Header } = await import('./Header')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')

    render(
      <MemoryRouter>
        <HermesI18nProvider><Header /></HermesI18nProvider>
      </MemoryRouter>
    )

    expect(await screen.findByText('Frontend v0.27.51 · abc1234 | Backend v0.9.99')).toBeTruthy()
  })

  it('frontend version 或 bundle SHA 缺失時顯示 degraded unversioned 狀態', async () => {
    vi.stubEnv('VITE_FRONTEND_VERSION', '')
    vi.stubEnv('VITE_BUNDLE_GIT_SHA', '')
    global.fetch = vi.fn().mockRejectedValue(new Error('health unavailable')) as unknown as typeof fetch
    vi.resetModules()
    const { default: Header } = await import('./Header')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')

    render(
      <MemoryRouter>
        <HermesI18nProvider><Header /></HermesI18nProvider>
      </MemoryRouter>
    )

    const badge = screen.getByTitle('這份前端 bundle 沒有版本資訊（未經發版流程建置），顯示的不是版號。')
    expect(badge.textContent).toBe('Frontend unversioned · unversioned-sha | Backend unversioned')
  })
})

/** N68：EcoLink 對比賽五幣結構上給不出資料（見 Header.tsx 該處註解），
 * 已從主導覽收起。這組測試守住兩件事：不准有人把它加回導覽、以及換上去的
 * /settings 入口不准再掉。用 render 後的實際 DOM 判定，不是字串比對檔案內容，
 * 所以改寫成 NavLink、換 i18n key、包一層元件都照樣抓得到。 */
describe('Header 導覽入口', () => {
  async function renderHeader() {
    vi.resetModules()
    const { default: Header } = await import('./Header')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')
    return render(
      <MemoryRouter>
        <HermesI18nProvider><Header /></HermesI18nProvider>
      </MemoryRouter>,
    )
  }

  it('不得把 /eco-link 掛回主導覽（點進去對五幣必定撲空）', async () => {
    const { container } = await renderHeader()
    const hrefs = [...container.querySelectorAll('a')].map((a) => a.getAttribute('href'))
    expect(hrefs).not.toContain('/eco-link')
  })

  it('/settings 有導覽入口——它是全站唯一沒有連結指向的可用頁', async () => {
    const { container } = await renderHeader()
    const hrefs = [...container.querySelectorAll('a')].map((a) => a.getAttribute('href'))
    expect(hrefs).toContain('/settings')
  })
})


describe('shared workspace active route', () => {
  it.each(['/analyze?coin=ETH', '/compare?coin=BTC&coin2=ETH', '/peer-metrics?asset=asset:op', '/history', '/status', '/costs'])('marks exactly one current route for %s', async (path) => {
    vi.resetModules()
    const { default: Header } = await import('./Header')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')
    const { container } = render(<MemoryRouter initialEntries={[path]}><HermesI18nProvider><Header /></HermesI18nProvider></MemoryRouter>)
    const current = container.querySelectorAll('[aria-current="page"]')
    expect(current).toHaveLength(1)
    expect(current[0].getAttribute('href')).toBe(path.split('?')[0])
    expect(container.querySelector('a[href="/"]')).toBeTruthy()
    expect(container.querySelectorAll('[data-nav-group="core"]').length).toBe(5)
    expect(container.querySelectorAll('[data-nav-group="monitoring"]').length).toBe(2)
  })
})

it('dismisses the mobile navigation on Escape and after selecting a route', async () => {
  vi.resetModules()
  const { default: Header } = await import('./Header')
  const { HermesI18nProvider } = await import('../hermes/hermesI18n')
  const { container } = render(<MemoryRouter><HermesI18nProvider><Header /></HermesI18nProvider></MemoryRouter>)
  const trigger = container.querySelector<HTMLButtonElement>('[aria-controls="app-header-navigation"]')!
  const compare = container.querySelector<HTMLAnchorElement>('a[href="/compare"]')!

  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  fireEvent.click(trigger)
  expect(trigger).toHaveAttribute('aria-expanded', 'true')
  compare.focus()
  fireEvent.keyDown(compare, { key: 'Escape' })
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(trigger).toHaveFocus()

  fireEvent.click(trigger)
  fireEvent.click(compare)
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(compare).toHaveAttribute('aria-current', 'page')
})

it.each(['/settings', '/settings/', '/Settings/', '/%73ettings', '/settings/unknown'])('#938 utility route matching for %s', async (path) => {
  vi.resetModules()
  const { default: Header } = await import('./Header')
  const { HermesI18nProvider } = await import('../hermes/hermesI18n')
  const { container } = render(<MemoryRouter initialEntries={[path]}><HermesI18nProvider><Header /></HermesI18nProvider></MemoryRouter>)
  const settings = container.querySelector('a[href="/settings"]')!
  expect(settings.getAttribute('aria-current')).toBe(path === '/settings/unknown' ? null : 'page')
})


it.each(['/%61nalyze', '/analyze/unknown'])('#938 core route matching for %s', async (path) => {
  vi.resetModules()
  const { default: Header } = await import('./Header')
  const { HermesI18nProvider } = await import('../hermes/hermesI18n')
  const { container } = render(<MemoryRouter initialEntries={[path]}><HermesI18nProvider><Header /></HermesI18nProvider></MemoryRouter>)
  expect(container.querySelector('a[href="/analyze"]')!.getAttribute('aria-current')).toBe(path === '/%61nalyze' ? 'page' : null)
})


it.each([
  { locale: 'zh-TW', core: '核心功能', monitoring: '監控', secondary: '次要工具與設定' },
  { locale: 'en', core: 'Core', monitoring: 'Monitoring', secondary: 'Tools and settings' },
])('#938 exposes visible and accessible tiers in $locale', async ({ locale, core, monitoring, secondary }) => {
  const previous = document.cookie.split('; ').find((item) => item.startsWith('trustforge_hermes_locale='))?.split('=')[1]
  document.cookie = `trustforge_hermes_locale=${locale}; path=/`
  try {
    vi.resetModules()
    const { default: Header } = await import('./Header')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')
    const { container } = render(<MemoryRouter initialEntries={['/status']}><HermesI18nProvider><Header /></HermesI18nProvider></MemoryRouter>)
    expect(container.querySelector('#header-nav-core')).toHaveTextContent(core)
    expect(container.querySelector('#header-nav-monitoring')).toHaveTextContent(monitoring)
    expect(container.querySelector('#header-nav-secondary')).toHaveTextContent(secondary)
    expect(container.querySelector('a[href="/analyze"]')).toHaveAccessibleDescription(new RegExp('^' + core))
    expect(container.querySelector('a[href="/status"]')).toHaveAccessibleDescription(new RegExp('^' + monitoring))
    expect(container.querySelector('a[href="/settings"]')).toHaveAccessibleDescription(secondary)
    expect(container.querySelector('a[href="/plan"]')).toHaveAccessibleDescription(core)
  } finally {
    document.cookie = previous ? `trustforge_hermes_locale=${previous}; path=/` : 'trustforge_hermes_locale=; path=/; max-age=0'
  }
})

function HistoryButtons() {
  const navigate = useNavigate()
  return <><button onClick={() => navigate(-1)}>Back</button><button onClick={() => navigate(1)}>Forward</button></>
}

it.each([
  { locale: 'zh-TW', compare: '雙幣比較', peer: '同層資產比較', purpose: '唯讀查詢資產與同層資產的指標快照' },
  { locale: 'en', compare: 'Two-coin comparison', peer: 'Peer asset comparison', purpose: 'Read metric snapshots for an asset and its peers in the same layer' },
])('WP06 names, purpose, location and history agree in $locale', async ({ locale, compare, peer, purpose }) => {
  document.cookie = `trustforge_hermes_locale=${locale}; path=/`
  try {
    vi.resetModules()
    const { default: Shell } = await import('./BridgeWorkspaceShell')
    const { HermesI18nProvider } = await import('../hermes/hermesI18n')
    const { container } = render(<MemoryRouter initialEntries={['/compare?coin=BTC&coin2=ETH']}><HermesI18nProvider><Shell><HistoryButtons /></Shell></HermesI18nProvider></MemoryRouter>)
    const twoCoin = screen.getByRole('link', { name: compare })
    const peerLink = screen.getByRole('link', { name: peer })
    expect(twoCoin).toHaveAttribute('aria-current', 'page')
    expect(twoCoin).toHaveAttribute('data-nav-group', 'core')
    expect(peerLink).toHaveAttribute('data-nav-group', 'secondary')
    expect(peerLink).toHaveAccessibleDescription(new RegExp(purpose))
    expect(container.querySelector('.bridge-hologram-bay')).toHaveAttribute('aria-label', compare)
    expect(container.querySelectorAll('a[href="/peer-metrics"]')).toHaveLength(1)
    fireEvent.click(peerLink)
    expect(peerLink).toHaveAttribute('aria-current', 'page')
    expect(twoCoin).not.toHaveAttribute('aria-current')
    expect(container.querySelector('.bridge-module-heading strong')).toHaveTextContent(peer)
    fireEvent.click(screen.getByRole('button', { name: 'Back' }))
    expect(twoCoin).toHaveAttribute('aria-current', 'page')
    expect(container.querySelector('.bridge-module-heading strong')).toHaveTextContent(compare)
    fireEvent.click(screen.getByRole('button', { name: 'Forward' }))
    expect(peerLink).toHaveAttribute('aria-current', 'page')
  } finally {
    document.cookie = 'trustforge_hermes_locale=; path=/; max-age=0'
  }
})

it('WP06 closes disclosure on outside blur without stealing focus', async () => {
  vi.resetModules()
  const { default: Header } = await import('./Header')
  const { HermesI18nProvider } = await import('../hermes/hermesI18n')
  const { container } = render(<MemoryRouter><HermesI18nProvider><Header /><button>Outside</button></HermesI18nProvider></MemoryRouter>)
  const trigger = container.querySelector<HTMLButtonElement>('[aria-controls="app-header-navigation"]')!
  fireEvent.click(trigger)
  const peer = screen.getByRole('link', { name: '同層資產比較' })
  act(() => {
    peer.focus()
    screen.getByRole('button', { name: 'Outside' }).focus()
  })
  expect(trigger).toHaveAttribute('aria-expanded', 'false')
  expect(screen.getByRole('button', { name: 'Outside' })).toHaveFocus()
})
