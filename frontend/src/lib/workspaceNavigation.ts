export const COMPARISON_NAMES = {
  compare: { 'zh-TW': '雙幣比較', en: 'Two-coin comparison' },
  peer: { 'zh-TW': '同層資產比較', en: 'Peer asset comparison' },
} as const

/** Shared IA only: routes remain compatible; module switching stays dashboard-owned. */
export const WORKSPACE_NAVIGATION = [
  { id: 'analyze', to: '/analyze', label: 'analyze', group: 'core', zh: '找出風險、原因與可追溯證據', en: 'Find risks, reasons, and traceable evidence' },
  { id: 'compare', to: '/compare', label: 'compare', group: 'core', zh: '並排查看兩個幣種各自的分析與證據', en: 'View independent analysis and evidence for two coins side by side' },
  { id: 'history', to: '/history', label: 'history', group: 'core', zh: '查看信任與資料完整度如何變化', en: 'Review trust and completeness over time' },
  { id: 'status', to: '/status', label: 'sources', group: 'monitoring', zh: '確認資料來源是否正常更新', en: 'Check whether sources are updating' },
  { id: 'costs', to: '/costs', label: 'costs', group: 'monitoring', zh: '查看分析使用量與模型費用', en: 'Review analysis usage and model cost' },
] as const


export type NavigationGroup = 'core' | 'monitoring' | 'secondary'
export const NAVIGATION_GROUP_LABELS = {
  core: { 'zh-TW': '核心功能', en: 'Core' },
  monitoring: { 'zh-TW': '監控', en: 'Monitoring' },
  secondary: { 'zh-TW': '次要工具與設定', en: 'Tools and settings' },
} as const

// Planning is a standalone core route, not an embedded dashboard module.
// Preserve its existing Header entry; homepage modules remain embedded.
export const CONTEXTUAL_NAVIGATION = [
  { to: '/plan', group: 'core', surface: 'header', zh: '規劃', en: 'PLAN' },
] as const

export const SECONDARY_NAVIGATION = [
  { to: '/asset-context', surfaces: ['header'] },
  { to: '/settings', surfaces: ['header'] },
  { to: '/peer-metrics', surfaces: ['header'], zh: '唯讀查詢資產與同層資產的指標快照', en: 'Read metric snapshots for an asset and its peers in the same layer' },
  { to: '/help', surfaces: ['header', 'dashboard'], dashboardAction: 'help-dialog' },
  { to: '/goals', surfaces: ['dashboard'], dashboardAction: 'goals-dialog' },
  { to: '/carbon', surfaces: ['dashboard'] },
] as const

// These remain contextual actions, not routes or authorization decisions.
export const DASHBOARD_SECONDARY_ACTIONS = ['beginner-mode', 'reduced-motion', 'ship-dialog'] as const
// Assistant remains an independently positioned contextual launcher, not a menu item.
export const DASHBOARD_CONTEXTUAL_ACTIONS = ['assistant'] as const

export function navigationGroupLabel(group: NavigationGroup, locale: 'zh-TW' | 'en') {
  return NAVIGATION_GROUP_LABELS[group][locale]
}

export function navigationGroup(to: string): NavigationGroup | undefined {
  if (to === '/') return 'core'
  const route = WORKSPACE_NAVIGATION.find((item) => item.to === to)
    ?? CONTEXTUAL_NAVIGATION.find((item) => item.to === to)
  if (route) return route.group
  if (SECONDARY_NAVIGATION.some((item) => item.to === to)) return 'secondary'
  return undefined
}

export function navigationPurpose(to: string, locale: 'zh-TW' | 'en'): string | undefined {
  const item = [...WORKSPACE_NAVIGATION, ...SECONDARY_NAVIGATION].find((entry) => entry.to === to)
  return item && 'zh' in item ? (locale === 'zh-TW' ? item.zh : item.en) : undefined
}
