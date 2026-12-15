// oxlint-disable react/only-export-components
import { createContext, useContext, type ReactNode } from 'react'
import type { AnalyzeData } from '../lib/types'

/** Explicit provenance for the numeric HUD trust score.  Calibrated confidence
 * is not a trust score and must never be assigned this field. */
export type HologramTrustScoreSource =
  | 'report-trust'
  | 'compare-report'
  | 'history-snapshot'
  | 'overview'

/** Some modules use `primaryValue` for calibrated confidence, history trust or
 * another measured value; keep that meaning explicit for display labels. */
export type HologramPrimaryValueKind = 'calibrated-confidence' | 'trust-score'

export type BridgeHologramData = {
  analysis?: AnalyzeData
  question?: string
  analysisMode?: string
  snapshotAt?: string
  runId?: string
  primaryLabel?: string
  secondaryLabel?: string
  primaryValue?: number
  secondaryValue?: number
  total?: number
  points?: number[]
  status?: string
  trustScore?: number
  trustScoreSource?: HologramTrustScoreSource
  primaryValueKind?: HologramPrimaryValueKind
  componentScores?: {
    reputation: number | null
    corroboration: number | null
    recency: number | null
    resistance: number | null
  }
  pipelineStages?: Array<{
    id: string
    label: string
    metric: string
    unit: string
    status: 'completed' | 'failed' | 'pending'
    facts?: Array<{ label: string; value: string }>
  }>
  workspaceStageMetrics?: Array<{
    metric: string
    unit: string
    status?: 'completed' | 'failed' | 'pending'
    facts?: Array<{ label: string; value: string }>
  }>
}

type BridgeHologramValue = {
  data: BridgeHologramData | null
  setData: (data: BridgeHologramData | null) => void
}

const BridgeHologramContext = createContext<BridgeHologramValue | null>(null)

export function BridgeHologramProvider({ value, children }: { value: BridgeHologramValue; children: ReactNode }) {
  return <BridgeHologramContext.Provider value={value}>{children}</BridgeHologramContext.Provider>
}

export function useBridgeHologram() {
  const value = useContext(BridgeHologramContext)
  if (!value) throw new Error('useBridgeHologram must be used inside BridgeHologramProvider')
  return value
}
