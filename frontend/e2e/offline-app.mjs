import assert from 'node:assert/strict'
import { mkdir, readFile, writeFile, readdir, stat, rm } from 'node:fs/promises'
import { createHash } from 'node:crypto'
import { execFileSync } from 'node:child_process'
import { createServer, preview } from 'vite'
import { chromium } from 'playwright'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export const variants = [
  { locale: 'zh-TW', width: 1280, height: 800 },
  { locale: 'en', width: 1280, height: 800 },
  { locale: 'zh-TW', width: 390, height: 844 },
  { locale: 'en', width: 390, height: 844 },
]
export const ok = data => ({ ok: true, data })
export const failure = code => ({ ok: false, error: { code, message: `Synthetic ${code}` } })
export const deferred = () => {
  let release
  const promise = new Promise(resolve => { release = resolve })
  return { promise, release }
}

const fixture = JSON.parse(await readFile(new URL('../src/lib/__fixtures__/live-analyze.json', import.meta.url), 'utf8')).data
export function report(run = 'e2e-run-1', question = 'Synthetic browser question') {
  const data = structuredClone(fixture)
  data.report.question = question
  data.report.market_judgment = `Synthetic report ${run}`
  data.report.decision_state = 'normal'
  data.execution.run_id = run
  data.execution_capabilities = {
    schema_version: 1,
    references: { execution_run_id: run, report_run_id: 'e2e-job-1', snapshot_id: 'e2e-snapshot-1' },
    requested: { data_mode: 'live', llm_mode: 'bedrock' },
    data: { status: 'cache' },
    extraction: { status: 'rules', model_invoked: false },
    stance: { status: 'cached', model_invoked: null },
    narration: { status: 'model', model_invoked: true },
    reason_codes: [],
  }
  return data
}

export const status = () => ({
  version: 'synthetic-e2e', uptime_seconds: 1, bedrock_capable: false, live_token_set: false,
  cache_backend: { name: 'fixture', connected: true, primary_connected: true, active_backend: 'fixture', degraded: false },
  freshness: {
    fresh: 1, stale: 1, missing: 4,
    entries: ['BTC', 'ETH'].flatMap(coin => ['one', 'two', 'three'].map((source, index) => ({
      source, coin, status: coin === 'ETH' || index === 2 ? 'missing' : index === 0 ? 'fresh' : 'stale',
      fetched_at: coin === 'ETH' || index === 2 ? null : 1797206400,
      age_seconds: coin === 'ETH' || index === 2 ? null : index === 0 ? 10 : 36000,
    }))),
  },
})

export function receipt(jobId = 'e2e-job-1', locale = 'en') {
  return ok({ schema_version: 'formal-run-receipt/v1', receipt_id: `receipt-${jobId}`,
    question_id: 'e2e-question-1', job_id: jobId, result_id: null, state: 'accepted', origin: 'manual',
    disposition: 'created', locale: locale === 'en' ? 'en' : 'zh-Hant',
    created_at: '2026-12-14T00:00:00Z', expires_at: null, fingerprint_version: 'analysis-question/v1' })
}

export function job(state, question, result = null) {
  return ok({ job_id: 'e2e-job-1', state, coin: 'BTC', mode: 'risk', question,
    current_stage: 'claim_extraction', error: state === 'failed' ? 'Synthetic worker failure' : null,
    origin: 'manual', priority: 0, queue_position: null, result })
}

// These ancillary calls are deliberately unavailable; a new unlisted API fails
// the case instead of silently acquiring a fixture or reaching a real backend.
const unavailable = new Set([
  '/api/whale-summary', '/api/hermes-upgrades', '/api/training-status', '/api/costs',
  '/api/peer-metrics', '/api/asset-context', '/api/carbon', '/api/eco-link',
  '/api/multi-angle/status',
])

export async function launchOfflineApp(suiteName = 'critical-journeys', { dist = null, sourceFile = `${suiteName}.test.mjs` } = {}) {
  const sourceFiles = ['offline-app.mjs', sourceFile, '../src/components/FormalRunConfirm.tsx', '../src/components/StatusStates.tsx', '../src/hermes/hermesI18n.tsx', '../src/components/QueryConsole.tsx', '../src/pages/AnalyzePage.tsx', '../src/pages/AdminPage.tsx', '../src/lib/__fixtures__/live-analyze.json']
  const sourceHashes = Object.fromEntries(await Promise.all(sourceFiles.map(async name => [name, createHash('sha256').update(await readFile(new URL(name, import.meta.url))).digest('hex')])))
  const runName = `${suiteName}-${new Date().toISOString().replace(/[:.]/g, '-')}`
  const artifactDir = new URL(`../../out/e2e/${runName}/`, import.meta.url)
  const cacheDir = new URL('vite-cache/', artifactDir)
  const gitSHA = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: new URL('../..', import.meta.url), encoding: 'utf8' }).trim()
  const escapedAPI = []
  const denyAPI = server => {
    server.middlewares.use((req, res, next) => {
      if (!/^\/api(?:\/|$)/.test(req.url || '')) return next()
      escapedAPI.push(`${req.method} ${new URL(req.url, 'http://localhost').pathname}`)
      res.statusCode = 599
      res.end('E2E requires every API request to be intercepted')
    })
  }
  const config = { configFile: false, cacheDir: cacheDir.pathname, root: new URL('..', import.meta.url).pathname,
    plugins: [react(), tailwindcss(), { name: 'e2e-no-backend', configureServer: denyAPI, configurePreviewServer: denyAPI }],
    server: { host: '127.0.0.1', port: 0, hmr: false, ws: false, proxy: {} },
    ...(dist ? { build: { outDir: dist }, preview: { host: '127.0.0.1', port: 0, proxy: {} } } : {}),
  }
  const vite = dist ? await preview(config) : await createServer(config)
  assert.deepEqual(dist ? vite.config.preview.proxy : vite.config.server.proxy, {})
  if (!dist) await vite.listen()
  const closeVite = () => dist ? new Promise((resolve, reject) => vite.httpServer.close(error => error ? reject(error) : resolve())) : vite.close()
  const origin = `http://127.0.0.1:${vite.httpServer.address().port}`
  let browser
  try { browser = await chromium.launch({ headless: true }) } catch (error) { await closeVite(); throw error }
  const results = []
  return {
    origin,
    async run(id, variant, body, handlers = {}) {
      const context = await browser.newContext({ viewport: { width: variant.width, height: variant.height }, reducedMotion: variant.motion || 'reduce', serviceWorkers: 'block' })
      const calls = [], unexpected = [], blockedExternal = [], blockedWebSockets = [], pageErrors = [], fixtureErrors = []
      await context.addInitScript(() => {
        const nativeFetch = window.fetch
        window.__trustforgeE2ERequestPolicies = []
        window.fetch = function (input, init) {
          const request = input instanceof Request ? input : null
          try {
            window.__trustforgeE2ERequestPolicies.push({ path: new URL(request?.url || String(input), location.href).pathname, method: init?.method || request?.method || 'GET', cache: init?.cache || request?.cache || 'default' })
          } catch { /* Observation must never replace native fetch error handling. */ }
          return Reflect.apply(nativeFetch, this, [input, init])
        }
      })
      await context.addCookies([
        { name: 'trustforge_hermes_locale', value: variant.locale, url: origin },
        { name: 'diandian_onboarding_done', value: '1', url: origin },
      ])
      await context.routeWebSocket('**/*', ws => {
        const target = new URL(ws.url())
        blockedWebSockets.push(`${target.protocol}//${target.host}${target.pathname}`)
        ws.close() // Never connectToServer, including Vite's development HMR socket.
        if (target.hostname !== '127.0.0.1' || ![new URL(origin).port, '0', '5173'].includes(target.port) || target.pathname !== '/') unexpected.push('unexpected WebSocket blocked')
      })
      await context.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url()), method = request.method()
        if (url.origin !== origin) {
          blockedExternal.push(url.origin)
          if (!['https://fonts.googleapis.com', 'https://fonts.gstatic.com'].includes(url.origin)) unexpected.push('unlisted external HTTP blocked')
          return route.abort()
        }
        if (!/^\/api(?:\/|$)/.test(url.pathname)) {
          if (method === 'GET') return route.continue()
          unexpected.push(`${method} ${url.pathname}`); return route.abort()
        }
        let payload = null
        if (['POST', 'PUT', 'PATCH'].includes(method)) {
          try { payload = request.postDataJSON() }
          catch { unexpected.push(`${method} ${url.pathname} non-JSON payload blocked`); return route.abort() }
        }
        calls.push({ method, path: url.pathname, query: url.search,
          key: url.pathname === '/api/analysis-question' ? request.headers()['idempotency-key'] : undefined,
          body: payload })
        const handler = handlers[`${method} ${url.pathname}`]
        if (handler) {
          try { return await handler(route, request, url) }
          catch (error) { fixtureErrors.push(error.stack || String(error)); return route.abort('failed').catch(() => {}) }
        }
        const data = {
          '/api/health': { status: 'ok', version: 'synthetic-e2e', uptime_seconds: 1 },
          '/api/overview': { coins: [] },
          '/api/status': status(),
          '/api/agentcore/status': { provider: 'builtin', selected: true, runtime_configured: false, state: 'inactive' },
          '/api/analysis-flow': { agent: 'hermes', state: 'idle', stages: [], updated_at: '2026-12-14T00:00:00Z' },
          '/api/analysis-journey': { jobs: [], dead_letters: [], updated_at: '2026-12-14T00:00:00Z' },
          '/api/analysis-question-context': { query: '', matches: [], conversation: [], retrieval: 'synthetic' },
          '/api/multi-angle': { multi_angle: null },
          '/api/history': { coin: url.searchParams.get('coin') || 'BTC', days: 7, history: [] },
          '/api/byok/providers': { enabled: true, providers: [
            { id: 'deepseek', origin: 'https://api.deepseek.com' },
            { id: 'openai', origin: 'https://api.openai.com' },
            { id: 'openrouter', origin: 'https://openrouter.ai' },
          ] },
        }[url.pathname]
        if (method === 'GET' && data) return route.fulfill({ json: ok(data) })
        if (method === 'GET' && ['/api/analysis-snapshot', '/api/comparison-snapshot'].includes(url.pathname)) {
          return route.fulfill({ status: 404, json: failure('snapshot_pending') })
        }
        if (method === 'GET' && unavailable.has(url.pathname)) return route.fulfill({ status: 503, json: failure('offline_fixture') })
        unexpected.push(`${method} ${url.pathname}`)
        return route.fulfill({ status: 500, json: failure('unexpected_test_api') })
      })
      const page = await context.newPage()
      page.setDefaultTimeout(7000)
      page.on('pageerror', error => pageErrors.push(error.message))
      let state = 'passed', caseError = null
      try {
        await body({ page, context, calls, origin, unexpected, artifactDir })
      } catch (error) {
        state = 'failed'
        caseError = error.stack || String(error)
        console.error(`${id} ${variant.locale} ${variant.width}: ${caseError}`)
        await mkdir(artifactDir, { recursive: true })
        await writeFile(new URL(`${id}-${variant.locale}-${variant.width}-failed.txt`, artifactDir), await page.locator('body').innerText()).catch(() => {})
        await page.screenshot({ path: new URL(`${id}-${variant.locale}-${variant.width}-failed.png`, artifactDir).pathname }).catch(() => {})
        throw error
      } finally {
        const requestPolicies = await page.evaluate(() => window.__trustforgeE2ERequestPolicies || []).catch(() => [])
        await context.close()
        if (unexpected.length || escapedAPI.length || pageErrors.length || fixtureErrors.length) state = 'failed'
        results.push({ id, purpose: id.startsWith('NC') ? 'expected negative-control rejection' : 'positive journey', ...variant, state, caseError, calls, unexpected, blockedWebSockets: [...new Set(blockedWebSockets)], blockedExternal: [...new Set(blockedExternal)], pageErrors, fixtureErrors, requestPolicies })
        assert.deepEqual(unexpected, [], 'unlisted API/WebSocket was blocked; add an explicit source-bound fixture')
        assert.deepEqual(escapedAPI, [], 'API escaped browser interception (server blocked it)')
        assert.deepEqual(pageErrors, [], 'application JavaScript errors')
        assert.deepEqual(fixtureErrors, [], 'fixture handler assertion/error; browser request was aborted')
      }
    },
    async close() {
      await browser.close()
      await closeVite()
      await mkdir(artifactDir, { recursive: true })
      const cacheFiles = await readdir(cacheDir, { recursive: true }).catch(() => [])
      const cacheBytes = (await Promise.all(cacheFiles.map(async name => { const entry = await stat(new URL(name, cacheDir)); return entry.isFile() ? entry.size : 0 }))).reduce((a, b) => a + b, 0)
      await rm(cacheDir, { recursive: true, force: true }) // Only this invocation's freshly created prebundle.
      const endGitSHA = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: new URL('../..', import.meta.url), encoding: 'utf8' }).trim()
      const endSourceHashes = Object.fromEntries(await Promise.all(sourceFiles.map(async name => [name, createHash('sha256').update(await readFile(new URL(name, import.meta.url))).digest('hex')])))
      const result = JSON.stringify({
        scope: 'actual React App / headless Chromium / synthetic intercepted APIs; not backend or paid acceptance',
        servedArtifact: dist || 'source / Vite development',
        at: new Date().toISOString(), gitSHA, endGitSHA, sourceHashes, endSourceHashes, escapedAPI, cache: { bytesBeforeRemoval: cacheBytes, removed: true }, artifactDir: artifactDir.pathname, results,
      }, null, 2)
      await writeFile(new URL('results.json', artifactDir), result, { flag: 'wx' })
      await writeFile(new URL(`../../out/e2e/${suiteName}.json`, import.meta.url), result)
      assert.equal(endGitSHA, gitSHA, 'HEAD changed during browser execution')
      assert.deepEqual(endSourceHashes, sourceHashes, 'consumed test/product source changed during browser execution')
    },
  }
}

export async function focused(locator) {
  await locator.waitFor({ state: 'visible' })
  await locator.page().waitForFunction(el => el.isConnected && document.activeElement === el, await locator.elementHandle())
}
export const posts = calls => calls.filter(call => call.method !== 'GET')

export const adminConfig = {
  daily_cap_usd: { config: null, env: '0', default: 3, effective: 0, source: 'env' },
  bedrock_enabled: { config: false, bedrock_model_id_set: false, effective: false, source: 'config' },
  multi_angle_narration_enabled: { config: false, env: null, default: false, effective: false, source: 'config' },
  hermes_autonomy_enabled: { config: false, env: null, effective: false, source: 'config' },
  live_token: { config_configured: false, config_last4: null, env_configured: false, effective_configured: false, source: 'none' },
  version: 1, updated_at: null, updated_by: null, exists: true, version_corrupt: false,
}
