import assert from 'node:assert/strict'
import test from 'node:test'
import { launchOfflineApp, ok, status } from './offline-app.mjs'

const variant = { locale: 'en', width: 1280, height: 800 }
// These controls expect the SAME browser assertions/boundary checks used by
// journeys to fail. An unexpected green or a different failure fails this test.
for (const kind of ['unknown-api', 'missed-browser-route', 'wrong-source-count']) {
  test(`NC ${kind} rejects its deliberate regression`, { timeout: 30000 }, async () => {
    const app = await launchOfflineApp('negative-control')
    try {
      await assert.rejects(() => app.run(`NC-${kind}`, variant, async ({ page, origin }) => {
        await page.goto(origin + '/?qa=1&reducedMotion=1')
        await page.locator('.source-freshness-summary dl').waitFor()
        if (kind === 'unknown-api') {
          const observed = await page.evaluate(async () => { const res = await fetch('/api/e2e-unlisted'); return { status: res.status, body: await res.json() } })
          assert.equal(observed.status, 500)
          assert.equal(observed.body.error.code, 'unexpected_test_api')
        } else if (kind === 'missed-browser-route') {
          // Deliberately bypass browser interception, only to this suite's own
          // ephemeral listener: the second layer must deny rather than proxy.
          const response = await fetch(origin + '/api/e2e-missed-browser-route')
          assert.equal(response.status, 599)
          assert.match(await response.text(), /every API request to be intercepted/)
        } else {
          assert.deepEqual(await page.locator('.source-freshness-summary dd').allTextContents(), ['1', '1', '1'])
        }
      }, kind === 'wrong-source-count' ? { 'GET /api/status': route => {
        const wrong = status()
        Object.assign(wrong.freshness.entries[0], { status: 'missing', fetched_at: null, age_seconds: null })
        return route.fulfill({ json: ok(wrong) })
      } } : {}), error => {
        assert.equal(error.name, 'AssertionError')
        if (kind === 'unknown-api') assert.match(error.message, /unlisted API\/WebSocket was blocked/)
        else if (kind === 'missed-browser-route') assert.match(error.message, /API escaped browser interception/)
        else { assert.deepEqual(error.actual, ['0', '1', '2']); assert.deepEqual(error.expected, ['1', '1', '1']) }
        console.log(`EXPECTED_REJECTION ${kind}: ${error.message.split('\n')[0]}`)
        return true
      })
    } finally { await app.close() }
  })
}
