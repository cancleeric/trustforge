import { describe, expect, it } from 'vitest'
import { normalizeExecutionCapabilities } from './executionCapabilities'
import { currentCapabilities, renderingCapabilities } from '../test-fixtures/executionCapabilities'

function expectUnknown(raw: unknown) {
  const summary = normalizeExecutionCapabilities(raw)
  expect(summary.value.data.status).toBe('unknown')
  for (const name of ['extraction', 'stance', 'narration'] as const) {
    expect(summary.value[name]).toEqual({ status: 'unknown', model_invoked: null })
  }
  return summary
}

describe('optional per-report capability normalization', () => {
  it.each([undefined, null])('keeps absent legacy metadata unknown, not not_run: %s', raw => {
    expect(expectUnknown(raw).notice).toBe('missing')
  })

  it.each([
    [], 'model', 1, { schema_version: 2 },
    { ...renderingCapabilities(), schema_version: '1' },
    { ...renderingCapabilities(), references: {} },
    { ...renderingCapabilities(), references: { ...renderingCapabilities().references, execution_run_id: 'run\n' } },
    { ...renderingCapabilities(), references: { ...renderingCapabilities().references, snapshot_id: 'https://host/?token=canary' } },
    { ...renderingCapabilities(), references: { ...renderingCapabilities().references, snapshot_id: 'a'.repeat(201) } },
    { ...renderingCapabilities(), data: { status: 'live' } },
    { ...renderingCapabilities(), extraction: { status: 'success', model_invoked: true } },
    { ...renderingCapabilities(), stance: { status: 'cached', model_invoked: 0 } },
    { ...renderingCapabilities(), narration: { status: 'model' } },
    { ...renderingCapabilities(), requested: { data_mode: 'live', llm_mode: 'openai' } },
    { ...renderingCapabilities(), reason_codes: [null] },
  ])('fails closed on malformed or future optional metadata (%#)', raw => {
    expect(expectUnknown(raw).notice).toBe('invalid')
  })

  it('separates known requested modes from the current producer unknown actual statuses', () => {
    const summary = expectUnknown(currentCapabilities())
    expect(summary.value.requested).toEqual({ data_mode: 'live', llm_mode: 'bedrock' })
    expect(summary.value.reason_codes).toEqual(['result_adoption_unverified'])
  })

  // These positive enums are UI-only contract fixtures, not backend acceptance.
  it.each(['sample', 'cache', 'official', 'mixed', 'unknown'] as const)('supports data status %s without reinterpreting it', status => {
    const fixture = renderingCapabilities()
    fixture.data.status = status
    expect(normalizeExecutionCapabilities(fixture).value.data.status).toBe(status)
  })

  it.each(['rules', 'cached', 'model', 'mixed', 'not_run', 'unknown'] as const)('supports step status %s independently of invocation', status => {
    const fixture = renderingCapabilities()
    fixture.extraction = { status, model_invoked: null }
    expect(normalizeExecutionCapabilities(fixture).value.extraction).toEqual({ status, model_invoked: null })
  })

  it.each([true, false, null])('does not derive result adoption from model_invoked=%s', modelInvoked => {
    const fixture = renderingCapabilities()
    fixture.extraction = { status: 'unknown', model_invoked: modelInvoked }
    expect(normalizeExecutionCapabilities(fixture).value.extraction).toEqual({ status: 'unknown', model_invoked: modelInvoked })
  })

  it('compares only the execution domain, not the different report job reference', () => {
    const fixture = renderingCapabilities('execution-a')
    fixture.references.report_run_id = 'different-job-domain'
    expect(normalizeExecutionCapabilities(fixture, { execution: { run_id: 'execution-a' } }).value.narration.status).toBe('model')
    const conflict = normalizeExecutionCapabilities(fixture, { execution: { run_id: 'execution-b' } })
    expect(conflict.notice).toBe('conflict')
    expect(conflict.value.narration.status).toBe('unknown')
    expect(conflict.value.requested.llm_mode).toBe('unknown')
  })

  it('does not manufacture a legacy-run binding when there is no real manifest', () => {
    expect(normalizeExecutionCapabilities(renderingCapabilities()).value.narration.status).toBe('model')
    expect(normalizeExecutionCapabilities(renderingCapabilities(), { execution: {} }).notice).toBe('invalid')
  })

  it('does not split plus or compare a side reference with the shared composite manifest', () => {
    const fixture = renderingCapabilities('execution+a')
    const result = normalizeExecutionCapabilities(fixture, {
      scope: 'comparison-side', execution: { run_id: 'execution+a+execution+b' },
    })
    expect(result.notice).toBeNull()
    expect(result.value.references.execution_run_id).toBe('execution+a')
    expect(result.value.narration.status).toBe('model')
  })

  it('respects adoption/scope reasons instead of displaying conflicting positive fields', () => {
    const fixture = renderingCapabilities()
    fixture.reason_codes = ['result_adoption_unverified']
    expectUnknown(fixture)
    fixture.reason_codes = ['ambiguous_execution_scope']
    const result = expectUnknown(fixture)
    expect(result.value.requested).toEqual({ data_mode: 'unknown', llm_mode: 'unknown' })
  })

  it('does not forward unknown reason text or extra payload fields', () => {
    const fixture = { ...renderingCapabilities(), reason_codes: ['<script>canary-secret</script>'], prompt: 'canary-private' }
    const result = expectUnknown(fixture)
    expect(result.unknownReason).toBe(true)
    expect(JSON.stringify(result)).not.toMatch(/canary|script|private/)
  })

  it('does not mutate the response while normalizing', () => {
    const fixture = renderingCapabilities()
    fixture.reason_codes = ['result_adoption_unverified']
    const original = JSON.stringify(fixture)
    normalizeExecutionCapabilities(fixture)
    expect(JSON.stringify(fixture)).toBe(original)
  })
})
