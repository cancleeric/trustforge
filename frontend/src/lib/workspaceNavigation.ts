/** Shared IA only: routes remain compatible; module switching stays dashboard-owned. */
export const WORKSPACE_NAVIGATION = [
  { id: 'analyze', to: '/analyze', label: 'analyze', group: 'core', zh: '找出風險、原因與可追溯證據', en: 'Find risks, reasons, and traceable evidence' },
  { id: 'compare', to: '/compare', label: 'compare', group: 'core', zh: '並排比較兩個資產的可信狀態', en: 'Compare two assets side by side' },
  { id: 'history', to: '/history', label: 'history', group: 'core', zh: '查看信任與資料完整度如何變化', en: 'Review trust and completeness over time' },
  { id: 'status', to: '/status', label: 'sources', group: 'monitoring', zh: '確認資料來源是否正常更新', en: 'Check whether sources are updating' },
  { id: 'costs', to: '/costs', label: 'costs', group: 'monitoring', zh: '查看分析使用量與模型費用', en: 'Review analysis usage and model cost' },
] as const
