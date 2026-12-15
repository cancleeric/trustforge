// HERMES 整站 redesign — 資料映射層。
//
// 把後端 `/api/overview` 的 `OverviewCoin[]` 對應成設計稿的「貨幣星系」模型
// （競賽固定五幣：BTC 核心 + 4 顆行星），並衍生 telemetry / 階段管線 /
// 信任分項 / 跨源背離等視覺所需結構。
//
// 視覺把五幣焊死在固定軌道位置（BTC 核心，ETH/SOL 內環、BNB/XRP 外環），
// 所以視覺佈局不隨資料增減而漂移；分數與色階只由真實 trust_score 驅動。
// overview 沒有某幣時，該幣必須是「無即時資料」——不得回退到設計稿數字。

import type { OverviewCoin, OverviewData } from './types'

export const HERMES_CYAN = '#4dd8e0'
export const HERMES_AMBER = '#e8b34d'
export const HERMES_RED = '#ff5f5f'

export type HermesTier = 'healthy' | 'moderate' | 'danger'

export const TIER_COLOR: Record<HermesTier, string> = {
  healthy: HERMES_CYAN,
  moderate: HERMES_AMBER,
  danger: HERMES_RED,
}

/** 無 live snapshot 時的中性色；刻意不借用 healthy/moderate/danger 三色。 */
export const NO_DATA_COLOR = '#526375'

export function tierColor(tier: HermesTier | null): string {
  return tier === null ? NO_DATA_COLOR : TIER_COLOR[tier]
}

export const TIER_LABEL: Record<HermesTier, string> = {
  healthy: 'HIGH TRUST',
  moderate: 'MODERATE TRUST',
  danger: 'LOW TRUST',
}

/** 與設計稿一致的分桶：>=75 healthy / >=50 moderate / 其餘 danger。 */
export function tierOf(score: number): HermesTier {
  if (score >= 75) return 'healthy'
  if (score >= 50) return 'moderate'
  return 'danger'
}

export type OrbitId = 'core' | 'A' | 'B'

export interface GalaxyIdentity {
  id: string
  name: string
  full: string
  /** 經濟權重 0–100 → 決定行星大小（視覺穩定，不隨分數變）。 */
  econ: number
  orbit: OrbitId
  /** 在軌道環上的位置：'top'（left:50%,top:0）或 'bottom'（top:100%）。 */
  pos: 'top' | 'bottom'
}

// 固定軌道佈局（econ 只控制相對視覺尺寸，不是即時市值）。
export const GALAXY_IDENTITIES: GalaxyIdentity[] = [
  { id: 'btc', name: 'BTC', full: 'Bitcoin', econ: 100, orbit: 'core', pos: 'top' },
  { id: 'eth', name: 'ETH', full: 'Ethereum', econ: 72, orbit: 'A', pos: 'top' },
  { id: 'sol', name: 'SOL', full: 'Solana', econ: 46, orbit: 'A', pos: 'bottom' },
  { id: 'bnb', name: 'BNB', full: 'BNB', econ: 52, orbit: 'B', pos: 'top' },
  { id: 'xrp', name: 'XRP', full: 'XRP', econ: 48, orbit: 'B', pos: 'bottom' },
]

// 與 trust/scoring.py DEFAULT_WEIGHTS 對齊。最後一項是操縱懲罰係數；UI
// 顯示 resistance = 1 - manipulation，但不可另造一套設計稿權重。
export const COMPONENT_LABELS = ['Reputation', 'Corroboration', 'Recency', 'Manipulation resistance']
export const COMPONENT_WEIGHTS = [50, 25, 15, 40]

export interface TrustComponent {
  label: string
  score: number
  weight: number
  barColor: string
}

export interface GalaxyCoin {
  id: string
  name: string
  full: string
  econ: number
  orbit: OrbitId
  pos: 'top' | 'bottom'
  /** 0–100 合成信任分；無 live snapshot 時為 null。 */
  score: number | null
  tier: HermesTier | null
  /** 是否有本次 live overview 的資料（不是設計稿或推導值）。 */
  hasData: boolean
  /** 4 個分項（0–100）。overview 只給總分，分項由總分推導並標示為 proxy；無資料時為空。 */
  comps: number[]
  /** 後端 manip_score（0–1，越高風險越高）；缺席為 null。 */
  manipScore: number | null
}

function scoreFromCoin(coin: OverviewCoin): { score: number; manipScore: number | null } | null {
  if (!Number.isFinite(coin.trust_score) || coin.trust_score < 0 || coin.trust_score > 1) return null
  const score = Math.round(coin.trust_score * 100)
  const manipScore = typeof coin.manip_score === 'number' && Number.isFinite(coin.manip_score)
    ? coin.manip_score
    : null
  if (!Number.isFinite(score)) return null
  return { score, manipScore }
}

/** 由總分誠實衍生 4 個分項（overview 無分項資料，不能補 0 假裝已評分，
 *  這裡是「視覺化衍生」：總分為主、各項依語意做確定性小偏移，
 *  danger 幣的 manipulation resistance 明顯壓低，manip_score 存在時優先採用）。 */
function deriveComponents(score: number, tier: HermesTier, manipScore: number | null): number[] {
  const clamp = (v: number) => Math.max(0, Math.min(100, Math.round(v)))
  const reputation = clamp(score + 2)
  const corroboration = clamp(score - 2)
  const recency = clamp(score + 4)
  let manipulation: number
  if (manipScore !== null) manipulation = clamp((1 - manipScore) * 100)
  else if (tier === 'danger') manipulation = clamp(score - 25)
  else if (tier === 'moderate') manipulation = clamp(score - 8)
  else manipulation = clamp(score + 2)
  return [reputation, corroboration, recency, manipulation]
}

export interface GalaxyModel {
  coins: GalaxyCoin[]
  byId: Record<string, GalaxyCoin>
  tierCounts: { healthy: number; moderate: number; danger: number }
  /** 是否有任何真實 overview 資料；false 時 UI 顯示無即時資料，不得補假分數。 */
  hasLiveData: boolean
  /** 沒有任何有效 live snapshot 的幣數；UI 用來顯示「未取得」而不是 0 分。 */
  missingCount: number
}

/** 把 overview 對應成 galaxy 模型；缺幣一律保持 hasData=false，不補假分數。 */
export function buildGalaxyModel(overview: OverviewData | null): GalaxyModel {
  const byCoin: Record<string, OverviewCoin> = {}
  if (overview?.coins) for (const c of overview.coins) byCoin[c.coin.toUpperCase()] = c

  let hasLiveData = false
  let missingCount = 0
  const coins: GalaxyCoin[] = GALAXY_IDENTITIES.map((idn) => {
    const raw = byCoin[idn.id.toUpperCase()]
    const parsed = raw ? scoreFromCoin(raw) : null
    const hasData = parsed !== null
    if (hasData) hasLiveData = true
    else missingCount += 1
    const score = parsed?.score ?? null
    const manipScore = parsed?.manipScore ?? null
    const tier = score === null ? null : tierOf(score)
    return {
      id: idn.id,
      name: idn.name,
      full: idn.full,
      econ: idn.econ,
      orbit: idn.orbit,
      pos: idn.pos,
      score,
      tier,
      hasData,
      comps: hasData && tier !== null && score !== null ? deriveComponents(score, tier, manipScore) : [],
      manipScore,
    }
  })

  const byId: Record<string, GalaxyCoin> = {}
  coins.forEach((c) => (byId[c.id] = c))
  const tierCounts = { healthy: 0, moderate: 0, danger: 0 }
  coins.forEach((c) => {
    if (c.hasData && c.tier !== null) tierCounts[c.tier] += 1
  })
  return { coins, byId, tierCounts, hasLiveData, missingCount }
}

// ── 選定貨幣衍生的階段管線 / 掃描 / 背離 ──────────────────────────────────

export interface StageDef {
  id: string
  step: string
  icon: string
  label: string
}

export const STAGE_DEFS: StageDef[] = [
  { id: 'scan', step: 'STAGE 1', icon: '◎', label: 'Source Scan' },
  { id: 'filter', step: 'STAGE 2', icon: '▽', label: 'Filter' },
  { id: 'crossverify', step: 'STAGE 3', icon: '⇄', label: 'Cross-Verify' },
  { id: 'manipulation', step: 'STAGE 4', icon: '⚠', label: 'Manipulation' },
  { id: 'composite', step: 'STAGE 5', icon: 'Σ', label: 'Composite Score' },
]

export interface ScanItem {
  name: string
  time: string
  credibility: number
  note: string
}
export interface CrossItem {
  stance: string
  claim: string
  source: string
  color: string
}
export interface StageReasoningStep {
  kind: string
  indent: number
  color: string
  text: string
}

export interface SelectedDerivation {
  scanned: number | null
  passedCount: number | null
  flaggedCount: number | null
  divergence: number | null
  divColor: string
  divDim: string
  divBd: string
  scanItems: ScanItem[]
  passedItems: string[]
  droppedItems: { name: string; reason: string }[]
  crossItems: CrossItem[]
  manipulationItems: string[]
  steps: StageReasoningStep[]
  components: TrustComponent[]
  /** 階段指標（供底部 StageBar 顯示 metric）。 */
  stageMetrics: Record<string, { metric: string | null; unit: string }>
}

/** 總覽未提供來源掃描／過濾事件、跨源訊號或操縱旗標，相關欄位必須保持未知。
 *  econ 僅控制星系大小；同次報告的證據由消費端另外接入。這裡不得生成任何
 *  「分析敘述」或模板來源，否則 overview 會被誤讀成一份正式報告。 */
export function deriveSelected(coin: GalaxyCoin): SelectedDerivation {
  const live = coin.hasData && coin.tier !== null && coin.score !== null
  // 總覽沒有跨來源訊號；不得把信任分等級合成成 divergence 的顏色或警示。
  const divColor = NO_DATA_COLOR
  const divDim = 'rgba(127,151,171,.10)'
  const divBd = 'rgba(127,151,171,.4)'

  const components: TrustComponent[] = live && coin.comps.length === COMPONENT_LABELS.length
    ? COMPONENT_LABELS.map((label, i) => {
        const componentScore = coin.comps[i]
        return {
          label,
          score: componentScore,
          weight: COMPONENT_WEIGHTS[i],
          barColor: TIER_COLOR[tierOf(componentScore)],
        }
      })
    : []

  // 總覽只有總分，沒有執行證據；以下欄位維持未知，不生成模板來源／敘述。
  const stageMetrics: Record<string, { metric: string | null; unit: string }> = {
    scan: { metric: null, unit: 'scanned' },
    filter: { metric: null, unit: 'passed' },
    crossverify: { metric: null, unit: 'divergence' },
    manipulation: { metric: null, unit: 'flagged' },
    composite: { metric: null, unit: '/ 100' },
  }

  return {
    scanned: null,
    passedCount: null,
    flaggedCount: null,
    divergence: null,
    divColor,
    divDim,
    divBd,
    scanItems: [],
    passedItems: [],
    droppedItems: [],
    crossItems: [],
    manipulationItems: [],
    steps: [],
    components, stageMetrics,
  }
}
