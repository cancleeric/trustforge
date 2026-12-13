import type { ExecutionCapabilities, ExecutionCapabilityStep } from './types'

export type CapabilityScope = 'single' | 'comparison-side'
export type CapabilityNotice = 'missing' | 'invalid' | 'conflict' | null
export type CapabilityReason = 'result_adoption_unverified' | 'ambiguous_execution_scope'
export interface CapabilitySummary {
  value: ExecutionCapabilities
  notice: CapabilityNotice
  unknownReason: boolean
}

const DATA_STATES = ['sample', 'cache', 'official', 'mixed', 'unknown'] as const
const STEP_STATES = ['rules', 'cached', 'model', 'mixed', 'not_run', 'unknown'] as const
const DATA_REQUESTS = ['sample', 'live', 'unknown'] as const
const MODEL_REQUESTS = ['off', 'bedrock', 'unknown'] as const
const REASONS: readonly CapabilityReason[] = ['result_adoption_unverified', 'ambiguous_execution_scope']
const REFERENCE = /^[A-Za-z0-9][A-Za-z0-9_.+-]{0,199}$/

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function member<T extends string>(value: unknown, allowed: readonly T[]): value is T {
  return typeof value === 'string' && allowed.some(item => item === value)
}

function reference(value: unknown): string | null | undefined {
  if (value === null) return null
  // Compare the entire match so JavaScript's end anchor cannot accept a final newline.
  return typeof value === 'string' && REFERENCE.exec(value)?.[0] === value ? value : undefined
}

function step(value: unknown): ExecutionCapabilityStep | null {
  if (!record(value) || !member(value.status, STEP_STATES)) return null
  if (value.model_invoked !== null && typeof value.model_invoked !== 'boolean') return null
  return { status: value.status, model_invoked: value.model_invoked }
}

function unknown(notice: CapabilityNotice): CapabilitySummary {
  return {
    value: {
      schema_version: 1,
      references: { execution_run_id: null, report_run_id: null, snapshot_id: null },
      requested: { data_mode: 'unknown', llm_mode: 'unknown' },
      data: { status: 'unknown' },
      extraction: { status: 'unknown', model_invoked: null },
      stance: { status: 'unknown', model_invoked: null },
      narration: { status: 'unknown', model_invoked: null },
      reason_codes: [],
    },
    notice,
    unknownReason: false,
  }
}

/** Read optional response metadata locally; malformed metadata never rejects the report.
 * The caller supplies the displayed response's real manifest, never a legacy UI fallback.
 * Comparison sides rely on the response's _a/_b field pairing: its shared/composite
 * manifest cannot independently validate a side, and '+' is not a splitting contract.
 */
export function normalizeExecutionCapabilities(
  raw: unknown,
  { execution, scope = 'single' }: { execution?: unknown; scope?: CapabilityScope } = {},
): CapabilitySummary {
  if (raw == null) return unknown('missing')
  if (!record(raw) || raw.schema_version !== 1 || !record(raw.references)
    || !record(raw.requested) || !record(raw.data)) return unknown('invalid')
  const executionId = reference(raw.references.execution_run_id)
  const reportId = reference(raw.references.report_run_id)
  const snapshotId = reference(raw.references.snapshot_id)
  const extraction = step(raw.extraction)
  const stance = step(raw.stance)
  const narration = step(raw.narration)
  if (executionId === undefined || reportId === undefined || snapshotId === undefined
    || !member(raw.requested.data_mode, DATA_REQUESTS)
    || !member(raw.requested.llm_mode, MODEL_REQUESTS)
    || !member(raw.data.status, DATA_STATES) || !extraction || !stance || !narration
    || !Array.isArray(raw.reason_codes) || !raw.reason_codes.every(code => typeof code === 'string')) {
    return unknown('invalid')
  }
  if (scope === 'single' && execution != null) {
    const expected = record(execution) ? reference(execution.run_id) : undefined
    if (expected === undefined || expected === null) return unknown('invalid')
    if (executionId !== null && expected !== executionId) return unknown('conflict')
  }
  const reasons = [...new Set(raw.reason_codes.filter(code => member(code, REASONS)))]
  const unknownReason = raw.reason_codes.some(code => !member(code, REASONS))
  const value: ExecutionCapabilities = {
    schema_version: 1,
    references: { execution_run_id: executionId, report_run_id: reportId, snapshot_id: snapshotId },
    requested: { data_mode: raw.requested.data_mode, llm_mode: raw.requested.llm_mode },
    data: { status: raw.data.status },
    extraction, stance, narration,
    reason_codes: reasons,
  }
  // These reasons do not establish adopted output, even if a future/malformed
  // response also supplies a positive enum. Invocation is not adoption either.
  if (reasons.length > 0 || unknownReason) {
    value.data = { status: 'unknown' }
    for (const name of ['extraction', 'stance', 'narration'] as const) {
      value[name] = { status: 'unknown', model_invoked: null }
    }
  }
  if (reasons.includes('ambiguous_execution_scope')) {
    value.requested = { data_mode: 'unknown', llm_mode: 'unknown' }
  }
  return { value, notice: null, unknownReason }
}
