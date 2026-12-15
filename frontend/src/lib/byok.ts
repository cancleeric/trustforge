import type { AnalyzeData } from './types'

export const BYOK_PROVIDERS = [
  { id: 'deepseek', label: 'DeepSeek', origin: 'https://api.deepseek.com' },
  { id: 'openai', label: 'OpenAI', origin: 'https://api.openai.com' },
  { id: 'openrouter', label: 'OpenRouter', origin: 'https://openrouter.ai' },
] as const
export type ByokProvider = typeof BYOK_PROVIDERS[number]['id']
export type ByokMetadata = {
  enabled: boolean
  providers: Array<{ id: string; origin: string }>
  reason: string
  installer_key?: { available: boolean; provider?: string | null }
}
export type ByokModels = { models: Array<{ id: string; label: string }>; model_access: 'not_tested' }
export type ByokNarrative = {
  text: string; provider: string; requested_model: string; returned_model: string
  usage: Record<string, number> | null; usage_status: string; context_origin: string
}
export type ByokEvidence = { coin: string; generated_at: string; excerpts: Array<{ source: string; claim: string }> }

/** Only the report already on screen. No network read, IDs, internal logs, URLs or entire report serialization. */
export function buildByokEvidence(data: AnalyzeData | undefined): ByokEvidence | undefined {
  if (!data?.report || !data.evidence?.length) return undefined
  const excerpts = data.evidence.slice(0, 10).map(item => ({
    source: item.source.slice(0, 120), claim: item.related_claim.slice(0, 700),
  })).filter(item => item.source && item.claim)
  if (!excerpts.length) return undefined
  return { coin: data.report.coin.slice(0, 20), generated_at: data.report.generated_at.slice(0, 80), excerpts }
}

export const BYOK_ERRORS = ['byok_disabled', 'invalid_request', 'invalid_key', 'model_not_available',
  'provider_rate_limited', 'provider_unavailable', 'provider_timeout_unknown', 'invalid_provider_response', 'server_busy'] as const

export async function byokRequest<T>(action: 'providers' | 'models' | 'test' | 'narrative', signal: AbortSignal,
  key?: string, body?: object): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (key) headers['X-TrustForge-Provider-Key'] = key
  const response = await fetch(`/api/byok/${action}`, {
    method: action === 'providers' ? 'GET' : 'POST', cache: 'no-store', credentials: 'same-origin',
    redirect: 'error', referrerPolicy: 'no-referrer', signal,
    headers: action === 'providers' ? {} : headers,
    body: body ? JSON.stringify(body) : undefined,
  })
  const value = await response.json()
  if (!response.ok || !value.data) {
    const code = value.error?.code
    throw new Error(BYOK_ERRORS.includes(code) ? code : 'provider_unavailable')
  }
  return value.data as T
}
