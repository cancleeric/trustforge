import { CONTEXTUAL_NAVIGATION, WORKSPACE_NAVIGATION, navigationGroup, navigationGroupLabel, navigationPurpose, type NavigationGroup } from '../lib/workspaceNavigation'
import { useEffect, useState, type ReactNode } from 'react'
import { Link, useMatch } from 'react-router-dom'
import ThemeToggle from './ThemeToggle'
import { getHealth } from '../lib/endpoints'
import { useHermesI18n } from '../hermes/hermesI18n'
import { useNavigationDisclosure } from '../lib/useNavigationDisclosure'

// Frontend identity is build-time metadata from frontend/package.json plus the
// bundle commit. Backend /api/health is runtime identity and must not overwrite it.
const FRONTEND_VERSION = import.meta.env.VITE_FRONTEND_VERSION || 'unversioned'
const BUNDLE_GIT_SHA = import.meta.env.VITE_BUNDLE_GIT_SHA || import.meta.env.VITE_GIT_SHA || ''
const BUNDLE_GIT_SHA_SHORT = import.meta.env.VITE_BUNDLE_GIT_SHA_SHORT || BUNDLE_GIT_SHA.slice(0, 7) || 'unversioned-sha'

function UtilityLink({ to, className, children }: { to: string; className: string; children: ReactNode }) {
  const match = useMatch({ path: to, end: true })
  const { locale } = useHermesI18n()
  const purpose = navigationPurpose(to, locale)
  const descriptionId = `header-nav-description-${to.slice(1)}`
  return <><Link to={to} className={className} data-nav-group={navigationGroup(to)} aria-describedby={purpose ? `header-nav-secondary ${descriptionId}` : 'header-nav-secondary'} aria-current={match ? 'page' : undefined}>{children}</Link>{purpose && <span id={descriptionId} hidden>{purpose}</span>}</>
}

function WorkspaceLink({ to, label, group, purpose }: { to: string; label: string; group: NavigationGroup; purpose?: string }) {
  const active = Boolean(useMatch({ path: to, end: true }))
  return (
    <>
    <Link to={to} data-nav-group={group} aria-describedby={purpose ? `header-nav-${group} header-nav-description-${to.slice(1)}` : `header-nav-${group}`} aria-current={active ? 'page' : undefined}
      className={`relative flex min-h-[24px] items-center whitespace-nowrap px-2 py-1 font-mono text-xs no-underline xl:h-full ${active ? 'text-tf-link' : 'text-tf-muted hover:text-tf-text'}`}
      style={active ? { textShadow: '0 0 8px rgba(77,216,224,.45)' } : {}}>
      {label}
      {active && <span className="absolute inset-x-1 bottom-0 h-[2px] bg-tf-link" aria-hidden="true" />}
    </Link>
    {purpose && <span id={`header-nav-description-${to.slice(1)}`} hidden>{purpose}</span>}
    </>
  )
}

export default function Header() {
  const [backendVersion, setBackendVersion] = useState<string | null>(null)
  const { locale, setLocale, t } = useHermesI18n()
  const navigation = useNavigationDisclosure()
  const isFrontendUnversioned = FRONTEND_VERSION === 'unversioned'
  const isBundleShaMissing = BUNDLE_GIT_SHA_SHORT === 'unversioned-sha'
  const backendLabel = backendVersion && !/^dev\b/.test(backendVersion)
    ? `Backend ${backendVersion}`
    : 'Backend unversioned'
  const isVersionDegraded = isFrontendUnversioned || isBundleShaMissing || !backendVersion || /^dev\b/.test(backendVersion)
  const navItems = [
    { to: '/', label: 'HERMES', group: 'core' as const },
    ...CONTEXTUAL_NAVIGATION.map((item) => ({ to: item.to, label: locale === 'zh-TW' ? item.zh : item.en, group: item.group })),
    ...WORKSPACE_NAVIGATION.map((item) => ({ ...item, label: t(item.label) })),
  ]

  useEffect(() => {
    const controller = new AbortController()
    void getHealth(controller.signal).then((response) => {
      if (response.ok) setBackendVersion(response.data.version)
    }).catch(() => {
      // Keep the build-time value visible if the health endpoint is briefly unavailable.
    })
    return () => controller.abort()
  }, [])

  return (
    <header
      className="app-header flex min-h-[52px] flex-wrap items-stretch gap-x-4 gap-y-2 border-b border-tf-border bg-tf-card px-4 py-2 sm:px-6"
      onKeyDown={navigation.onKeyDown}
      onBlur={navigation.onBlur}
    >
      {/* N35: 實測 194x20，寬度夠但高度只有 20px，低於 24px 最小點擊目標。 */}
      <Link to="/" className="app-header-home inline-flex min-h-[24px] items-center gap-2 self-center no-underline">
        <span
          style={{
            width: 16, height: 16, position: 'relative', transform: 'rotate(45deg)',
            border: '1.5px solid var(--color-tf-link)', borderRadius: 2, display: 'inline-block',
          }}
        >
          <span style={{ position: 'absolute', inset: 3, background: 'var(--color-tf-link)', opacity: 0.85 }} />
        </span>
        <span className="font-mono text-sm font-bold tracking-[1.6px] text-tf-text">
          TRUSTFORGE <span style={{ color: 'var(--color-tf-link)' }}>HERMES</span>
        </span>
      </Link>

      <button
        type="button"
        className="mobile-nav-trigger app-header-nav-trigger"
        ref={navigation.triggerRef}
        aria-expanded={navigation.expanded}
        aria-controls="app-header-navigation"
        onClick={navigation.toggle}
      >
        <span aria-hidden="true">{navigation.expanded ? '×' : '☰'}</span>
        {t('navigation')}
      </button>
      <div
        className="app-header-navigation"
        id="app-header-navigation"
        data-expanded={navigation.expanded}
        onClick={(event) => {
          if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey
            && event.target instanceof Element && event.target.closest('a[href]')) navigation.dismiss()
        }}
      >
      <nav aria-label={t('mainNav')} className="flex w-full min-w-0 flex-wrap items-center gap-1">
        {(['core', 'monitoring'] as const).map((group) => (
          <div key={group} role="group" aria-labelledby={`header-nav-${group}`} className="flex max-w-full flex-wrap items-center gap-1">
            <span id={`header-nav-${group}`} className="self-center whitespace-nowrap px-1 font-mono text-xs text-tf-muted">{navigationGroupLabel(group, locale)}</span>
            {navItems.filter((item) => item.group === group).map((item) => (
              <WorkspaceLink key={item.to} to={item.to} label={item.label} group={group} purpose={navigationPurpose(item.to, locale)} />
            ))}
          </div>
        ))}
      </nav>

      {/* Frontend bundle identity and backend runtime identity are intentionally
          separate: /api/health can only describe the backend process. */}
      <span
        title={isVersionDegraded ? t('hdrUnversionedTitle') : t('hdrDeployVersionTitle')}
        className={`self-center rounded border px-2 py-0.5 font-mono text-xs ${
          isVersionDegraded ? 'border-tf-warn/50 text-tf-warn' : 'border-tf-muted/40 text-tf-muted'
        }`}
      >{`Frontend ${FRONTEND_VERSION} · ${BUNDLE_GIT_SHA_SHORT} | ${backendLabel}`}</span>
      <button type="button" aria-label={t('language')} onClick={() => setLocale(locale === 'zh-TW' ? 'en' : 'zh-TW')} className="self-center rounded border border-tf-border bg-transparent px-2 py-1 font-mono text-xs text-tf-muted hover:text-tf-text">
        {locale === 'zh-TW' ? 'EN' : '繁中'}
      </button>
      <div role="group" aria-labelledby="header-nav-secondary" className="flex max-w-full flex-wrap items-center gap-3">
      <span id="header-nav-secondary" className="self-center font-mono text-xs text-tf-muted">{navigationGroupLabel('secondary', locale)}</span>
      <UtilityLink to="/asset-context" className="flex min-h-[24px] items-center self-center font-mono text-xs text-tf-muted no-underline hover:text-tf-text">
        {t('hdrAssetContext')}
      </UtilityLink>
      {/* ⛔ N68：EcoLink（/eco-link）刻意不掛在主導覽——請不要「順手加回來」。
          原因是結構性的、不是資料還沒補：`src/trustforge/ecolink.py` 的
          `OFFICIAL_ECOLINK_HOSTS` 只放行 arbitrum.foundation / blog.arbitrum.io /
          forum.arbitrum.foundation / gov.optimism.io / ethereum.org 五個官方網域，
          來源不在名單內的 fixture 一律被 `_ensure_allowlisted_host` 擋掉。
          也就是說 EcoLink 依設計只能涵蓋 ETH L2 生態，對比賽指定的 COIN_POOL
          （BTC/ETH/SOL/BNB/XRP —— 五條互不相依的 L1）永遠給不出路徑，
          點進去幾乎必定撲空。CEO 實測回報「只有 ARB 有東西 其他也是空的」。
          要恢復這個連結的前提是先擴充 allowlist 並補進真實的官方依賴邊；
          在那之前把它擺在跟「資產脈絡查詢」平起平坐的位置就是在誤導使用者。
          ⚠️ 不接受的「修法」：替五幣捏造依賴邊讓畫面有東西——`ImpactPath`
          的 docstring 明訂路徑只是「可能相關」而非因果，造資料正是它禁止的事。
          路由本身保留在 App.tsx，深連結、既有測試、內部示範都還能用。
          `EcoLinkPage.test.tsx` 有一條測試把 chip 綁死在 fixture 真的收錄的資產。 */}
      {/* N68：空出來的位子換成 /settings。那頁本來就存在、雙語齊全、主題切換
          是真的串 lib/theme.ts，但全站沒有任何連結指向它——只能手打網址。
          用一個「有路由沒入口」的可用頁，換掉一個「有入口沒資料」的死路。 */}
      <UtilityLink to="/settings" className="flex min-h-[24px] items-center self-center font-mono text-xs text-tf-muted no-underline hover:text-tf-text">
        {t('settings')}
      </UtilityLink>
      <UtilityLink to="/peer-metrics" className="flex min-h-[24px] items-center self-center font-mono text-xs text-tf-muted no-underline hover:text-tf-text">
        {t('hdrPeerCompare')}
      </UtilityLink>
      <UtilityLink to="/help" className="flex min-h-[24px] items-center self-center font-mono text-xs text-tf-muted no-underline hover:text-tf-text">
        ? {t('help')}
      </UtilityLink>
      </div>
      <span className="self-center">
        <ThemeToggle />
      </span>
      </div>
    </header>
  )
}
