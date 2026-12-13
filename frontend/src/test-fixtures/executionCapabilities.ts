import type { AnalyzeData, ExecutionCapabilities } from '../lib/types'

/** Matches WP10's current conservative producer; these are not real run receipts. */
export function currentCapabilities(run = 'execution-btc'): ExecutionCapabilities {
  return {
    schema_version: 1,
    references: { execution_run_id: run, report_run_id: 'job-fixture', snapshot_id: 'snapshot-fixture' },
    requested: { data_mode: 'live', llm_mode: 'bedrock' },
    data: { status: 'unknown' },
    extraction: { status: 'unknown', model_invoked: null },
    stance: { status: 'unknown', model_invoked: null },
    narration: { status: 'unknown', model_invoked: null },
    reason_codes: ['result_adoption_unverified'],
  }
}

/** Positive states exercise UI contract rendering, not current backend production. */
export function renderingCapabilities(run = 'execution-btc'): ExecutionCapabilities {
  return {
    ...currentCapabilities(run),
    data: { status: 'cache' },
    extraction: { status: 'rules', model_invoked: false },
    stance: { status: 'cached', model_invoked: null },
    narration: { status: 'model', model_invoked: true },
    reason_codes: [],
  }
}

export function capabilityAnalysis(coin = 'BTC', run = 'execution-btc'): AnalyzeData {
  return {
    version: 'fixture',
    report: {
      coin, question_type: 'multi_source', question: 'Fixture question',
      market_judgment: 'Fixture report remains visible', facts: ['Fixture fact'],
      inferences: [], key_basis: [], confidence: 0.6, limits: ['Original report limit remains'],
      could_flip: ['More evidence'], contrarian: [], generated_at: '2026-12-14T00:00:00Z',
      direction: 'neutral', cross_source_signal: null,
      calibrated_confidence: 0.6, decision_state: 'normal',
    },
    evidence: [{ source: 'fixture-source', fetched_at: '2026-12-14T00:00:00Z',
      content_reference: 'Fixture citation remains', related_claim: 'Fixture fact',
      source_url: 'https://example.com/fixture', kind: 'news', trust: 0.6,
      trust_components: {}, flags: [], info_flags: [] }],
    trust_radar: {},
    trust_components_aggregate: { reputation: null, corroboration: null, recency: null, manipulation: null },
    price_provenance: {}, execution_log: [],
    execution: { agent: 'hermes', run_id: run, started_at: '2026-12-14T00:00:00Z',
      elapsed_sec: 1, budget_sec: 900, nodes: [] },
    execution_capabilities: currentCapabilities(run),
  }
}
