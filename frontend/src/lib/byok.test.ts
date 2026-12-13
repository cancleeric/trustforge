import { expect, test } from 'vitest'
import { buildByokEvidence } from './byok'
import type { AnalyzeData } from './types'

test('page evidence projection contains only bounded explicit public fields', () => {
  expect(buildByokEvidence(undefined)).toBeUndefined()
  const input = { report: { coin: 'BTC', generated_at: '2026-12-13' },
    evidence: Array.from({ length: 100 }, () => ({ source: 'public', related_claim: 'a'.repeat(2000), source_url: 'https://private.invalid' })),
    execution_log: ['secret-internal'], run_id: 'not-exported', private: 'hidden',
  } as unknown as AnalyzeData
  const output = buildByokEvidence(input)!
  expect(output.excerpts).toHaveLength(10)
  expect(output.excerpts[0].claim).toHaveLength(700)
  expect(JSON.stringify(output)).not.toMatch(/secret-internal|not-exported|private|hidden/)
  expect(Object.keys(output)).toEqual(['coin', 'generated_at', 'excerpts'])
})
