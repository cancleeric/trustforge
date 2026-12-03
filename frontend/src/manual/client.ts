export type ManualInput = {
  coin: string
  query: string
  claims: Array<{
    text: string
    document: { kind: string; source: string; text: string; timestamp: string; url: string }
    independent_sources: string[]
  }>
}

export type ManualRun = {
  run_id: string
  created_at: string
  mode: 'manual_rules'
  kernel_version: string
  claims: Array<{ text: string; trust: number; components: Record<string, number>; manip_flags: string[] }>
  persisted: true
  llm_used: false
  limitations: string[]
  input: ManualInput
}

export type Capabilities = { mode: 'manual_rules'; llm: false; background_work: false }

async function request(path: string, init?: RequestInit): Promise<unknown> {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 20_000)
  try {
    const response = await fetch(path, { ...init, signal: controller.signal, cache: 'no-store', credentials: 'same-origin' })
    if (!response.ok) throw new Error(`服務暫時無法完成操作（HTTP ${response.status}）。`)
    return await response.json()
  } catch (cause) {
    if (controller.signal.aborted) {
      throw new Error(init?.method === 'POST'
        ? '提交等候逾時，保存結果未知。請勿盲目重送；保留本次輸入並先確認服務狀態。'
        : '讀取等候逾時，請稍後再讀取。')
    }
    if (init?.method === 'POST') {
      throw new Error('本次提交未取得可確認的成果，保存結果可能未知。請勿盲目重送；先確認服務狀態。')
    }
    throw cause
  } finally { clearTimeout(timer) }
}

export async function capabilities(): Promise<Capabilities> {
  const value = await request('/api/capabilities') as Partial<Capabilities>
  if (value?.mode !== 'manual_rules' || value.llm !== false || value.background_work !== false) {
    throw new Error('目前服務不是已核對的手動模式，已停止提交。')
  }
  return value as Capabilities
}

function checkedRun(raw: unknown): ManualRun {
  const value = raw as Partial<ManualRun> | null
  if (!value || typeof value.run_id !== 'string' || typeof value.created_at !== 'string'
    || typeof value.kernel_version !== 'string' || value.mode !== 'manual_rules'
    || value.persisted !== true || value.llm_used !== false || !Array.isArray(value.claims)
    || !value.claims.length || !checkedInput(value.input) || !Array.isArray(value.limitations)
    || !value.limitations.every(item => typeof item === 'string')
    || !value.claims.every(claim => typeof claim?.text === 'string'
      && typeof claim.trust === 'number' && Number.isFinite(claim.trust)
      && claim.trust >= 0 && claim.trust <= 1 && claim.components !== null
      && typeof claim.components === 'object' && !Array.isArray(claim.components)
      && Object.values(claim.components).every(item => typeof item === 'number' && Number.isFinite(item))
      && Array.isArray(claim.manip_flags) && claim.manip_flags.every(item => typeof item === 'string'))) {
    throw new Error('服務回傳未通過完整性檢查；未顯示為已保存成果。')
  }
  return value as ManualRun
}

function checkedInput(raw: unknown): raw is ManualInput {
  const input = raw as Partial<ManualInput> | null
  return !!input && typeof input.coin === 'string' && typeof input.query === 'string'
    && Array.isArray(input.claims) && input.claims.length > 0
    && input.claims.every(claim => typeof claim?.text === 'string'
      && !!claim.document && ['kind', 'source', 'text', 'timestamp', 'url'].every(key =>
        typeof claim.document[key as keyof typeof claim.document] === 'string')
      && Array.isArray(claim.independent_sources)
      && claim.independent_sources.every(source => typeof source === 'string'))
}

export async function submitRun(input: ManualInput): Promise<ManualRun> {
  return checkedRun(await request('/api/manual/runs', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input),
  }))
}

export async function readRun(id: string): Promise<ManualRun> {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id)) throw new Error('請輸入有效的分析識別碼（小寫 UUID）。')
  return checkedRun(await request('/api/manual/runs/result', {
    headers: { 'X-TrustForge-Run-Id': id },
  }))
}
