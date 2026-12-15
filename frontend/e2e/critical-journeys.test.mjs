import assert from 'node:assert/strict'
import test, { before, after } from 'node:test'
import { readFile } from 'node:fs/promises'
import { launchOfflineApp, variants, ok, failure, deferred, report, receipt, job, focused, posts, status, adminConfig } from './offline-app.mjs'

let app
before(async () => { app = await launchOfflineApp() })
after(async () => { await app?.close() })
const copy = locale => locale === 'en' ? {
  task: 'ORDER TO HERMES', submit: 'Re-run analysis', random: 'Random competition question',
  confirm: 'Confirm run', cancel: 'Cancel', noData: 'No analysis data yet', retry: '↻ Retry',
  newRequest: 'Start a new request', modeLabel: 'Analysis mode', modeValue: 'Rule-based trust analysis (LLM off)',
  admin: 'Admin token', enter: 'Enter admin console', show: 'Show Admin Token', lock: 'Lock and clear token',
  report: 'Download report', evidence: 'Download evidence', log: 'Download run log',
} : {
  task: '交付 Hermes 的任務', submit: '立即重新分析', random: '隨機競賽題目',
  confirm: '確認執行', cancel: '取消', noData: '尚無分析資料', retry: '↻ 重新嘗試',
  newRequest: '建立新請求', modeLabel: '分析方式', modeValue: '規則式信任分析（未啟用 LLM）',
  admin: '管理 token', enter: '進入管理面', show: '顯示 Admin Token', lock: '鎖定並清除 token',
  report: '下載報告', evidence: '下載證據', log: '下載執行紀錄',
}
const url = (origin, path) => `${origin}${path}`
async function home(page, origin) {
  await page.goto(url(origin, '/?qa=1&reducedMotion=1'))
  await page.locator('.source-freshness-summary dl').waitFor()
}
async function follow(page, path) {
  const link = page.locator(`a[href="${path}"]`).first()
  if (!await link.isVisible()) await page.locator('.app-header-nav-trigger').click()
  await link.click()
}
async function mobileMenuKeyboard(page, triggerSelector, menuSelector) {
  const trigger = page.locator(triggerSelector), menu = page.locator(menuSelector)
  assert.equal(await trigger.getAttribute('aria-expanded'), 'false')
  await trigger.focus()
  await page.keyboard.press('Tab')
  assert.equal(await menu.evaluate(e => e.contains(document.activeElement)), false, 'collapsed navigation is absent from the Tab order')
  await trigger.focus()
  await page.keyboard.press('Space')
  await page.waitForFunction(e => e.getAttribute('aria-expanded') === 'true', await trigger.elementHandle())
  await page.keyboard.press('Tab')
  assert.equal(await menu.evaluate(e => e.contains(document.activeElement)), true, 'keyboard enters the expanded navigation')
  await page.keyboard.press('Escape')
  await focused(trigger)
  assert.equal(await trigger.getAttribute('aria-expanded'), 'false')
  assert.equal(await menu.isVisible(), false)
  await menu.locator('a,button').first().evaluate(e => e.focus())
  await focused(trigger)
}
async function reportLimits(page, data) {
  await page.locator('#technical-analysis > summary').click()
  await page.locator('#technical-analysis [role="tab"]').nth(2).click()
  await page.locator('#known-limits').waitFor()
  assert.deepEqual(await page.locator('#known-limits li').allTextContents(), data.report.limits)
}
const formal = page => page.getByRole('dialog')
async function dialogReady(page, c) {
  await formal(page).waitFor()
  await focused(formal(page).getByRole('button', { name: c.confirm, exact: true }))
}
async function confirm(page, c) { await dialogReady(page, c); await formal(page).getByRole('button', { name: c.confirm, exact: true }).click() }
const q = 'Synthetic browser question'
async function begin(page, origin, c) {
  await page.goto(url(origin, '/analyze'))
  await page.locator('#qc-q').fill(q)
  await page.locator('form button[type="submit"]').click()
  await confirm(page, c)
}


for (const v of variants) {
  const c = copy(v.locale), label = `${v.locale} ${v.width}x${v.height}`

  test(`J02 navigation, deep link and back/forward ${label}`, { timeout: 30000 }, async () => {
    await app.run('J02', v, async ({ page, origin, calls }) => {
      await page.goto(url(origin, '/home'))
      await page.waitForURL(origin + '/')
      await home(page, origin)
      if (v.width < 560) await mobileMenuKeyboard(page, '.hermes-rail-nav-trigger', '#home-navigation')
      for (const [module, name] of [['analyze', v.locale === 'en' ? 'ANALYZE' : '分析'], ['compare', v.locale === 'en' ? 'Two-coin comparison' : '雙幣比較']]) {
        const action = page.locator(`#home-navigation button[aria-describedby$="description-${module}"]`)
        assert.equal(await action.innerText(), name)
        if (v.width < 560) await page.locator('.hermes-rail-nav-trigger').click()
        await action.waitFor()
        await action.click()
        await page.waitForURL(target => target.searchParams.get('workspace') === module)
        await page.waitForFunction(element => element.getAttribute('aria-current') === 'page', await action.elementHandle())
        assert.equal(await action.getAttribute('aria-current'), 'page')
      }
      const comparisonURL = page.url()
      await page.getByRole('link', { name: /including L2|含 L2/ }).click()
      await page.waitForURL('**/peer-metrics')
      await page.goBack(); await page.waitForURL(comparisonURL)
      await page.goForward(); await page.waitForURL('**/peer-metrics')
      const historyRead = page.waitForResponse(response => { const target = new URL(response.url()); return target.pathname === '/api/history' && target.searchParams.get('coin') === 'ETH' && target.searchParams.get('days') === '7' })
      await page.goto(url(origin, '/history?coin=ETH&days=7'))
      await historyRead
      await page.locator('#hist-days').waitFor()
      assert.equal(await page.locator('#hist-days').inputValue(), '7')
      assert.equal(await page.locator('#hist-coin').getByRole('radio', { name: 'ETH', exact: true }).getAttribute('aria-checked'), 'true')
      assert(calls.some(call => call.path === '/api/history' && new URLSearchParams(call.query).get('coin') === 'ETH' && new URLSearchParams(call.query).get('days') === '7'))
      assert.equal(new URL(page.url()).searchParams.get('coin'), 'ETH')
      assert.equal(new URL(page.url()).searchParams.get('days'), '7')
      assert.equal(await page.locator('a[aria-current="page"][href="/history"]').count(), 1)
      if (v.width < 560) await mobileMenuKeyboard(page, '.app-header-nav-trigger', '#app-header-navigation')
      assert.deepEqual(posts(calls), [])
    })
  })

  test(`J03 home example and both formal cancel focus paths ${label}`, { timeout: 30000 }, async () => {
    await app.run('J03', v, async ({ page, origin, calls }) => {
      await home(page, origin)
      const task = page.getByRole('textbox', { name: c.task, exact: true })
      assert.equal(await task.count(), 1)
      const previous = await task.inputValue()
      await page.getByRole('button', { name: c.random, exact: true }).click()
      assert.notEqual(await task.inputValue(), previous)
      assert.equal(await formal(page).count(), 0)
      await task.dispatchEvent('keydown', { key: 'Enter', code: 'Enter', isComposing: true })
      assert.equal(await formal(page).count(), 0, 'composition Enter does not submit')
      await page.getByRole('button', { name: c.submit, exact: true }).click()
      await dialogReady(page, c)
      await page.keyboard.press('Tab')
      await focused(formal(page).getByRole('button', { name: c.cancel, exact: true }))
      await page.keyboard.press('Shift+Tab')
      await focused(formal(page).getByRole('button', { name: c.confirm, exact: true }))
      assert.deepEqual(posts(calls), [])
      await page.keyboard.press('Escape')
      await formal(page).waitFor({ state: 'detached' })
      await focused(v.width < 560 ? page.locator('form button[type="submit"]') : page.getByRole('button', { name: c.submit, exact: true }))
      assert.equal(new URL(page.url()).searchParams.has('q'), false)
      await page.goto(url(origin, '/?qa=1&reducedMotion=1'))
      await task.fill(q)
      await task.press('Enter')
      await dialogReady(page, c)
      await formal(page).getByRole('button', { name: c.cancel, exact: true }).click()
      await formal(page).waitFor({ state: 'detached' })
      await focused(v.width < 560 ? page.locator('#qc-q') : page.getByRole('textbox', { name: c.task, exact: true }))
      for (const fromButton of [true, false]) {
        await home(page, origin)
        await task.fill(q)
        if (fromButton) {
          await page.getByRole('button', { name: c.submit, exact: true }).focus()
          await page.keyboard.press('Enter')
          await dialogReady(page, c)
          await formal(page).getByRole('button', { name: c.cancel, exact: true }).click()
        } else {
          await task.press('Enter')
          await dialogReady(page, c)
          await page.keyboard.press('Escape')
        }
        await formal(page).waitFor({ state: 'detached' })
        const target = v.width < 560
          ? page.locator(fromButton ? 'form button[type="submit"]' : '#qc-q')
          : fromButton ? page.getByRole('button', { name: c.submit, exact: true }) : task
        await focused(target)
        assert.equal(new URL(page.url()).searchParams.has('q'), false)
      }
      await page.reload()
      await page.locator('.hermes-dashboard').waitFor()
      await page.goBack()
      await page.waitForURL(origin + '/?qa=1&reducedMotion=1')
      await page.locator('.hermes-dashboard').waitFor()
      assert.equal(new URL(page.url()).searchParams.has('q'), false)
      assert.equal(await formal(page).count(), 0)
      assert.deepEqual(posts(calls), [], 'cancel/reload never creates a formal job')
    })
  })

  test(`J04 source counts, missing, failure and unknown ${label}`, { timeout: 30000 }, async () => {
    let failed = false
    await app.run('J04', v, async ({ page, origin, calls }) => {
      await page.clock.install()
      await home(page, origin)
      const summary = page.locator('.source-freshness-summary')
      assert.deepEqual(await summary.locator('dd').allTextContents(), ['1', '1', '1'])
      await page.getByRole('button', { name: /Focus Ethereum|聚焦 Ethereum/, exact: true }).click()
      await summary.getByRole('heading', { name: /ETH/ }).waitFor()
      assert.deepEqual(await summary.locator('dd').allTextContents(), ['0', '0', '3'])
      await summary.getByText(/missing cells do not mean provider failures|缺席不代表供應商故障/).waitFor()
      const previousTime = await summary.locator('time').getAttribute('datetime')
      failed = true
      await page.clock.fastForward(31000)
      await summary.getByText(/This check failed|本次檢查失敗/).waitFor()
      assert.deepEqual(await summary.locator('dd').allTextContents(), ['0', '0', '3'])
      assert.equal(await summary.locator('time').getAttribute('datetime'), previousTime)
      assert.deepEqual(posts(calls), [])
    }, { 'GET /api/status': async route => route.fulfill(failed
      ? { status: 502, json: failure('upstream_error') }
      : { json: ok(status()) }) })
    await app.run('J04-unknown', v, async ({ page, origin }) => {
      await page.goto(url(origin, '/?coin=SOL&qa=1&reducedMotion=1'))
      await page.locator('.source-freshness-summary').getByText(/No tracked|尚無此幣種/).waitFor()
      assert.equal(await page.locator('.source-freshness-summary dd').count(), 0)
    })
    const invalid = status()
    invalid.freshness.entries.push({ ...invalid.freshness.entries[0] })
    await app.run('J04-invalid', v, async ({ page, origin }) => {
      await page.goto(origin + '/?qa=1&reducedMotion=1')
      await page.locator('.source-freshness-summary').getByText(/could not be read|無法判讀/).waitFor()
      assert.equal(await page.locator('.source-freshness-summary dd').count(), 0)
    }, { 'GET /api/status': route => route.fulfill({ json: ok(invalid) }) })
  })

  test(`J05 confirmed job loading, partial result and no duplicate submit ${label}`, { timeout: 30000 }, async () => {
    const gate = deferred(), data = report('e2e-partial')
    let polls = 0
    data.report.decision_state = 'abstain'
    await app.run('J05', v, async ({ page, origin, calls }) => {
      const initialRead = page.waitForResponse(response => new URL(response.url()).pathname === '/api/multi-angle' && response.ok())
      await page.goto(url(origin, '/analyze'))
      await initialRead
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
      await page.getByText(c.noData, { exact: true }).waitFor()
      assert.equal(await page.getByText(c.noData, { exact: true }).count(), 1)
      await page.locator('#qc-q').fill(q)
      await page.locator('form button[type="submit"]').click()
      await formal(page).getByRole('button', { name: c.confirm, exact: true }).dblclick()
      await page.getByText(/Manual priority in progress|手動優先處理中/).waitFor()
      await page.getByText(/trust_reasoning/).first().waitFor()
      assert.equal(await page.getByText(c.noData, { exact: true }).count(), 0)
      assert.equal(await page.locator('form button[type="submit"]').isDisabled(), true)
      gate.release()
      await page.getByText(data.report.market_judgment, { exact: true }).waitFor()
      await page.getByText(/Partial|部分|降級/).first().waitFor()
      await page.locator('.tf-loading-state').waitFor({ state: 'detached' })
      assert.equal(await page.locator('form button[type="submit"]').isEnabled(), true)
      await reportLimits(page, data)
      assert.equal(posts(calls).length, 1)
    }, {
      'POST /api/analysis-question': route => route.fulfill({ json: receipt('e2e-job-1', v.locale) }),
      'GET /api/analysis-job': async route => {
        polls++
        if (polls === 1) return route.fulfill({ json: job('queued', q) })
        if (polls === 2) return route.fulfill({ json: { ...job('running', q), data: { ...job('running', q).data, current_stage: 'trust_reasoning' } } })
        await gate.promise
        return route.fulfill({ json: job('completed', q, data) }).catch(() => {})
      },
    }).finally(() => gate.release())
  })

  test(`J06 retry identity and previous result retention ${label}`, { timeout: 30000 }, async () => {
    const gate = deferred(), first = report('retained-A'), second = report('replacement-B')
    let registrations = 0
    await app.run('J06', v, async ({ page, origin, calls }) => {
      await page.clock.install()
      await begin(page, origin, c)
      await page.getByText('upstream_error', { exact: true }).waitFor()
      await page.getByRole('button', { name: c.retry, exact: true }).click()
      await page.getByText(first.report.market_judgment, { exact: true }).waitFor()
      const initial = posts(calls)
      assert.equal(initial.length, 2)
      assert.equal(initial[0].key, initial[1].key, 'transport retry reuses formal intent')
      await page.locator('form button[type="submit"]').click()
      await confirm(page, c)
      await page.getByText(/previous full result stays shown|目前保留顯示上一個完整結果/).waitFor()
      assert.equal(await page.getByText(first.report.market_judgment, { exact: true }).isVisible(), true)
      gate.release()
      await page.getByRole('alert').waitFor()
      assert.equal(await page.getByText(first.report.market_judgment, { exact: true }).isVisible(), true)
      await page.clock.fastForward(20000)
      assert.equal(posts(calls).length, 3, 'non-busy failure does not automatically resubmit')
      await page.locator('form button[type="submit"]').click()
      await confirm(page, c)
      await page.getByText(second.report.market_judgment, { exact: true }).waitFor()
      const requests = posts(calls)
      assert.equal(requests.length, 4)
      assert.notEqual(requests[2].key, requests[1].key, 'explicit rerun creates a fresh intent')
      assert.notEqual(requests[3].key, requests[2].key, 'another explicit rerun creates another intent')
      assert.equal(await page.getByText(first.report.market_judgment, { exact: true }).count(), 0)
    }, {
      'POST /api/analysis-question': async route => {
        registrations++
        if (registrations === 1) return route.fulfill({ status: 502, json: failure('upstream_error') })
        if (registrations === 3) { await gate.promise; return route.fulfill({ status: 502, json: failure('upstream_error') }).catch(() => {}) }
        return route.fulfill({ json: receipt('e2e-job-1', v.locale) }).catch(() => {})
      },
      'GET /api/analysis-job': route => route.fulfill({ json: job('completed', q, registrations < 4 ? first : second) }),
    }).finally(() => gate.release())
  })

  test(`J06b terminal budget 429 requires a confirmed new request with a new key ${label}`, { timeout: 30000 }, async () => {
    let registrations = 0
    const recovered = report('e2e-new-request-recovered')
    await app.run('J06b', v, async ({ page, origin, calls }) => {
      await begin(page, origin, c)
      await page.getByRole('alert').waitFor()
      assert.equal(await page.getByRole('button', { name: c.retry, exact: true }).count(), 0, 'terminal 429 must not offer same-key retry')
      const first = posts(calls)
      assert.equal(first.length, 1)
      await page.getByRole('button', { name: c.newRequest, exact: true }).click()
      await formal(page).waitFor()
      assert.equal(await formal(page).getByText(c.modeLabel, { exact: true }).count(), 1)
      assert.equal(await formal(page).getByText(c.modeValue, { exact: true }).count(), 1)
      await confirm(page, c)
      await page.getByText(recovered.report.market_judgment, { exact: true }).waitFor()
      const second = posts(calls)
      assert.equal(second.length, 2, 'one initial terminal request plus one explicit new request')
      assert.notEqual(second[1].key, second[0].key, 'new request uses a fresh Idempotency-Key')
      assert.equal(second[1].body.fresh, true, 'new request is a fresh formal intent')
    }, {
      'POST /api/analysis-question': route => {
        registrations += 1
        if (registrations === 1) return route.fulfill({ status: 429, json: failure('analysis_budget_unavailable') })
        return route.fulfill({ json: receipt('e2e-job-1', v.locale) })
      },
      'GET /api/analysis-job': route => route.fulfill({ json: job('completed', q, recovered) }),
    })
  })

  test(`J07 existing job reconnect and mismatched job fail closed ${label}`, { timeout: 30000 }, async () => {
    for (const kind of ['matching', 'coin', ...(v.locale === 'en' && v.width === 1280 ? ['mode', 'question'] : [])]) {
      const mismatch = kind !== 'matching'
      await app.run(mismatch ? `J07-mismatch-${kind}` : 'J07', v, async ({ page, origin, calls }) => {
        await page.goto(url(origin, `/analyze?coin=BTC&mode=risk&q=${encodeURIComponent(q)}&job=e2e-job-1`))
        if (mismatch) await page.getByText('analysis_job_mismatch', { exact: true }).waitFor()
        else {
          await page.getByText('Synthetic report reconnect', { exact: true }).waitFor()
          await page.reload()
          await page.getByText('Synthetic report reconnect', { exact: true }).waitFor()
        }
        assert.equal(await formal(page).count(), 0)
        assert.deepEqual(posts(calls), [])
      }, { 'GET /api/analysis-job': route => route.fulfill({ json: {
        ...job('completed', q, report('reconnect')),
        data: { ...job('completed', q, report('reconnect')).data, coin: kind === 'coin' ? 'ETH' : 'BTC', mode: kind === 'mode' ? 'sentiment' : 'risk', question: kind === 'question' ? `${q} different` : q },
      } }) })
    }
  })

  test(`J07 late old job cannot replace newly selected asset ${label}`, { timeout: 30000 }, async () => {
    const oldSeen = deferred(), late = deferred(), newResult = report('new-ETH')
    newResult.report.coin = 'ETH'
    const oldResult = report('late-BTC')
    await app.run('J07-late', v, async ({ page, origin, calls }) => {
      await page.goto(origin + `/analyze?coin=BTC&mode=risk&q=${encodeURIComponent(q)}&job=old-btc`)
      await oldSeen.promise
      await follow(page, '/analyze')
      await page.getByText(c.noData, { exact: true }).waitFor()
      await page.locator('#qc-coin').getByRole('radio', { name: 'ETH', exact: true }).click()
      await page.locator('#qc-q').fill(q)
      await page.locator('form button[type="submit"]').click()
      assert.deepEqual(posts(calls), [], 'switching the draft alone never registers')
      await confirm(page, c)
      await page.getByText(newResult.report.market_judgment, { exact: true }).waitFor()
      late.release()
      await page.clock.install()
      await page.clock.fastForward(3000)
      assert.equal(await page.getByText(oldResult.report.market_judgment, { exact: true }).count(), 0)
      assert.equal(await page.getByText(newResult.report.market_judgment, { exact: true }).isVisible(), true)
      assert.equal(new URL(page.url()).searchParams.get('coin'), 'ETH')
      assert.equal(posts(calls).length, 1)
      assert.equal(posts(calls)[0].body.coin, 'ETH')
    }, {
      'POST /api/analysis-question': route => route.fulfill({ json: receipt('new-eth', v.locale) }),
      'GET /api/analysis-job': async (route, request, target) => {
        if (target.searchParams.get('job_id') === 'old-btc') {
          oldSeen.release(); await late.promise
          return route.fulfill({ json: { ...job('completed', q, oldResult), data: { ...job('completed', q, oldResult).data, job_id: 'old-btc' } } }).catch(() => {})
        }
        return route.fulfill({ json: { ...job('completed', q, newResult), data: { ...job('completed', q, newResult).data, coin: 'ETH', job_id: 'new-eth' } } })
      },
    }).finally(() => late.release())
  })

  test(`J08 admin draft masking, session reuse and lock ${label}`, { timeout: 30000 }, async () => {
    const marker = 'synthetic-admin-123456'
    await app.run('J08', v, async ({ page, origin, calls, context }) => {
      const consoleMessages = []
      page.on('console', message => consoleMessages.push(message.text()))
      await page.goto(url(origin, '/admin'))
      const input = page.getByLabel(c.admin, { exact: true })
      await page.getByRole('button', { name: c.enter, exact: true }).click()
      assert.equal(calls.filter(x => x.path === '/api/admin/config').length, 0)
      await input.fill(`  ${marker}  `)
      assert.equal(await input.getAttribute('type'), 'password')
      const showControl = page.locator('button[aria-controls="tf-admin-token"]')
      assert.equal(await showControl.getAttribute('aria-pressed'), 'false')
      assert.equal(await showControl.getAttribute('type'), 'button')
      await page.getByRole('button', { name: c.show, exact: true }).focus()
      await page.keyboard.press('Space')
      assert.equal(await input.getAttribute('type'), 'text')
      assert.equal(await showControl.getAttribute('aria-pressed'), 'true')
      assert.equal(calls.filter(x => x.path === '/api/admin/config').length, 0, 'keyboard Show never submits')
      await follow(page, '/settings')
      await page.waitForURL('**/settings')
      await input.waitFor({ state: 'detached' })
      await page.goBack()
      await page.waitForURL('**/admin')
      await input.waitFor()
      assert.equal(await input.inputValue(), '', 'unsubmitted draft does not survive leaving the page')
      assert.equal(await input.getAttribute('type'), 'password')
      await input.fill(`  ${marker}  `)
      await showControl.click()
      assert.equal(await input.getAttribute('type'), 'text')
      await page.getByRole('button', { name: c.enter, exact: true }).click()
      await page.getByRole('button', { name: c.lock, exact: true }).waitFor()
      assert.equal(await input.count(), 0, 'successful submit replaces the credential field; no visible token remains')
      assert.equal((await page.locator('body').innerText()).includes(marker), false)
      const policies = await page.evaluate(() => window.__trustforgeE2ERequestPolicies.filter(x => x.path === '/api/admin/config'))
      assert.deepEqual(policies.map(x => [x.method, x.cache]), [['GET', 'no-store']])
      assert.equal(await page.evaluate(() => sessionStorage.getItem('tf-admin-token')), marker)
      assert.equal(await page.evaluate(s => JSON.stringify(Object.entries(localStorage)).includes(s), marker), false)
      assert.equal(page.url().includes(marker), false)
      await page.getByRole('button', { name: c.lock, exact: true }).click()
      assert.equal(await input.inputValue(), '')
      assert.equal(await input.getAttribute('type'), 'password')
      assert.equal(await page.evaluate(() => sessionStorage.getItem('tf-admin-token')), null)
      assert.equal(await showControl.getAttribute('aria-pressed'), 'false')
      assert.deepEqual(posts(calls), [])
      const other = await context.newPage(); await other.goto(origin + '/admin')
      assert.equal(await other.getByLabel(c.admin, { exact: true }).inputValue(), '')
      await input.fill(marker)
      await page.getByRole('button', { name: c.enter, exact: true }).click()
      await page.getByRole('button', { name: c.lock, exact: true }).waitFor()
      await page.reload()
      await page.getByRole('button', { name: c.lock, exact: true }).waitFor()
      assert.equal(consoleMessages.some(text => text.includes(marker)), false, 'credential canary is absent from browser console')
    }, {
      'GET /api/admin/config': (route, request) => {
        assert.equal(request.headers()['x-admin-token'], marker)
        return route.fulfill({ json: ok(adminConfig) })
      },
      ...Object.fromEntries(['/api/admin/audit', '/api/admin/backend-providers', '/api/admin/cmc', '/api/admin/whale-alert']
        .map(path => [`GET ${path}`, route => route.fulfill({ status: 503, json: failure('offline_fixture') })])),
    })
  })

  test(`J08 synthetic save keeps admin credential out of payload, URL and local storage ${label}`, { timeout: 30000 }, async () => {
    const marker = 'synthetic-admin-123456'
    await app.run('J08-save', v, async ({ page, origin, calls }) => {
      await page.goto(origin + '/admin')
      await page.getByLabel(c.admin, { exact: true }).fill(marker)
      await page.getByRole('button', { name: c.enter, exact: true }).click()
      await page.getByRole('button', { name: c.lock, exact: true }).waitFor()
      await page.getByRole('spinbutton', { name: v.locale === 'en' ? 'Daily spend cap (USD)' : '每日花費上限（USD）', exact: true }).fill('1')
      await page.getByRole('button', { name: v.locale === 'en' ? 'Save cap' : '儲存上限', exact: true }).click()
      await page.getByText(v.locale === 'en' ? 'Config version v2' : '設定版本 v2', { exact: true }).waitFor()
      const policies = await page.evaluate(() => window.__trustforgeE2ERequestPolicies.filter(x => x.path === '/api/admin/config'))
      assert.deepEqual(policies.map(x => [x.method, x.cache]), [['GET', 'no-store'], ['PUT', 'no-store']])
      const writes = posts(calls)
      assert.equal(writes.length, 1)
      assert.equal(writes[0].method, 'PUT')
      assert.deepEqual(writes[0].body, { daily_cap_usd: 1, expected_version: 1 })
      assert.equal(JSON.stringify(writes[0]).includes(marker), false)
      assert.equal(page.url().includes(marker), false)
      assert.equal(await page.evaluate(value => JSON.stringify(Object.entries(localStorage)).includes(value), marker), false)
      assert.equal((await page.locator('body').innerText()).includes(marker), false)
    }, {
      'GET /api/admin/config': route => route.fulfill({ json: ok(adminConfig) }),
      'PUT /api/admin/config': (route, request) => {
        assert.equal(request.headers()['x-admin-token'], marker)
        return route.fulfill({ json: ok({ ...adminConfig, version: 2, daily_cap_usd: { ...adminConfig.daily_cap_usd, config: 1 } }) })
      },
      ...Object.fromEntries(['/api/admin/audit', '/api/admin/backend-providers', '/api/admin/cmc', '/api/admin/whale-alert']
        .map(path => [`GET ${path}`, route => route.fulfill({ status: 503, json: failure('offline_fixture') })])),
    })
  })

  test(`J09 admin failures are neutral and never automatically retried ${label}`, { timeout: 30000 }, async () => {
    const cases = [
      [401, 'unauthorized', /Authentication failed|認證未通過/],
      [404, 'not_found', /admin entry is unavailable|管理入口不可用/],
      [429, 'rate_limited', /Too many attempts|嘗試次數過多/],
      [502, 'upstream_error', /temporarily unavailable|暫時無法使用/],
      ['html404', null, /admin entry is unavailable|管理入口不可用/],
      ['network', null, /temporarily unavailable|暫時無法使用/],
      ['timeout', null, /Verification timed out|驗證請求逾時/],
    ]
    for (const [http, code, message] of cases) {
      const seen = deferred()
      await app.run(`J09-${http}`, v, async ({ page, origin, calls }) => {
        await page.clock.install()
        await page.goto(origin + '/admin')
        await page.getByLabel(c.admin, { exact: true }).fill('synthetic-admin-123456')
        await page.getByRole('button', { name: c.show, exact: true }).click()
        assert.equal(await page.getByLabel(c.admin, { exact: true }).getAttribute('type'), 'text')
        await page.getByRole('button', { name: c.enter, exact: true }).click()
        if (http === 'timeout') {
          await seen.promise
          await page.clock.fastForward(10001)
        }
        await page.getByText(message).waitFor()
        await page.clock.fastForward(20000)
        assert.equal(calls.filter(x => x.path === '/api/admin/config').length, 1)
        assert.equal(await page.evaluate(() => sessionStorage.getItem('tf-admin-token')), null)
        assert.equal((await page.locator('body').innerText()).includes('Raw backend detail'), false)
        assert.equal(await page.getByLabel(c.admin, { exact: true }).getAttribute('type'), 'password')
        assert.equal(await page.locator('button[aria-controls="tf-admin-token"]').getAttribute('aria-pressed'), 'false')
        const manualRead = page.waitForRequest(request => new URL(request.url()).pathname === '/api/admin/config')
        await page.getByRole('button', { name: c.enter, exact: true }).click()
        await manualRead
        if (http === 'timeout') await page.clock.fastForward(10001)
        await page.getByText(message).waitFor()
        await page.clock.fastForward(20000)
        assert.equal(calls.filter(x => x.path === '/api/admin/config').length, 2, 'only explicit manual retry creates the second read')
        assert.equal(await page.evaluate(() => sessionStorage.getItem('tf-admin-token')), null)
        assert.equal(await page.getByLabel(c.admin, { exact: true }).getAttribute('type'), 'password')
      }, { 'GET /api/admin/config': route => {
        seen.release()
        if (http === 'network') return route.abort('connectionrefused')
        if (http === 'timeout') return undefined // Deliberately unanswered; browser's real request deadline aborts.
        if (http === 'html404') return route.fulfill({ status: 404, contentType: 'text/html', body: '<h1>Raw backend detail must not be disclosed</h1>' })
        return route.fulfill({ status: http, json: { ok: false, error: { code, message: 'Raw backend detail must not be disclosed' } } })
      } })
    }
  })

  test(`J10 same-run capability projection fails closed ${label}`, { timeout: 30000 }, async () => {
    for (const kind of ['positive', 'current-unknown', 'legacy', 'mismatch', 'bad-version', 'bad-enum', ...(v.locale === 'en' && v.width === 1280 ? ['called-unverified'] : [])]) {
      const data = report(`capability-${kind}`)
      if (kind === 'current-unknown') {
        data.execution_capabilities.reason_codes = ['result_adoption_unverified']
        data.execution_capabilities.data.status = 'unknown'
        for (const step of ['extraction', 'stance', 'narration']) data.execution_capabilities[step] = { status: 'unknown', model_invoked: null }
      }
      if (kind === 'called-unverified') data.execution_capabilities.reason_codes = ['result_adoption_unverified']
      if (kind === 'bad-version') data.execution_capabilities.schema_version = 2
      if (kind === 'bad-enum') data.execution_capabilities.data.status = 'unverified-positive'
      if (kind === 'legacy') delete data.execution_capabilities
      if (kind === 'mismatch') data.execution_capabilities.references.execution_run_id = 'another-run'
      await app.run(`J10-${kind}`, v, async ({ page, origin, calls }) => {
        await page.goto(origin + `/analyze?coin=BTC&q=${encodeURIComponent(q)}&job=e2e-job-1`)
        const cap = page.getByTestId('execution-capabilities-summary')
        await cap.waitFor()
        const values = await cap.locator('dd').allTextContents()
        if (kind === 'positive') {
          assert.match(values.join('|'), /Cache|快取/)
          assert.match(values.join('|'), /Rule-based|規則/)
        } else assert.deepEqual(values, Array(4).fill(v.locale === 'en' ? 'Unknown' : '未知'), 'all four capabilities must be unknown')
        if (['positive', 'current-unknown', 'called-unverified'].includes(kind)) {
          await cap.getByText(v.locale === 'en' ? 'Requested at submission (not actual execution)' : '送出時的請求（不代表實際執行）', { exact: true }).waitFor()
          assert.match(await cap.innerText(), /Bedrock/)
          await cap.locator('details > summary').click()
          await cap.getByText(v.locale === 'en' ? 'An observed call does not establish adoption, success, or an updated trust score.' : '觀察到呼叫不代表結果已採用或成功，也不代表信任分數已更新。', { exact: true }).waitFor()
          assert.match(await cap.locator('li').nth(2).innerText(), kind === 'positive' ? /Model call recorded|記錄到模型呼叫/ : /Model-call status unknown|呼叫情況未知/)
          if (kind !== 'positive') assert.equal(await cap.getByTestId('capability-narration').innerText(), v.locale === 'en' ? 'Unknown' : '未知')
        }
        const score = page.locator('section[aria-labelledby="executive-summary-title"]').getByTestId('score-context')
        assert.match(await score.locator('p').first().innerText(), new RegExp(`${Math.round(data.report.confidence * 100)}\\s*/\\s*100`))
        await reportLimits(page, data)
        assert.deepEqual(posts(calls), [])
      }, { 'GET /api/analysis-job': route => route.fulfill({ json: job('completed', q, data) }) })
    }
  })

  test(`J10 comparison side pairing survives composite identifiers ${label}`, { timeout: 30000 }, async () => {
    for (const equalComposite of [false, true]) {
      const a = report('side-A'), b = report('side-B')
      b.report.coin = 'ETH'
      a.execution_capabilities.data.status = 'official'
      b.execution_capabilities.data.status = 'cache'
      const composite = 'unrelated-one+unrelated-two'
      if (equalComposite) a.execution_capabilities.references.execution_run_id = composite
      const payload = { version: 'synthetic', execution: { ...a.execution, run_id: composite }, execution_log: [] }
      for (const field of ['report', 'evidence', 'trust_radar', 'trust_components_aggregate', 'price_provenance', 'execution_capabilities']) {
        payload[`${field}_a`] = a[field]; payload[`${field}_b`] = b[field]
      }
      await app.run(`J10-comparison-${equalComposite}`, v, async ({ page, origin, calls }) => {
        await page.goto(origin + '/compare?coin=BTC&coin2=ETH&q=Synthetic%20comparison')
        const summaries = page.getByTestId('execution-capabilities-summary')
        await summaries.nth(1).waitFor()
        assert.equal(await summaries.count(), 2)
        assert.equal(await summaries.nth(0).getByTestId('capability-data').innerText(), v.locale === 'en' ? 'Official data' : '官方資料')
        assert.equal(await summaries.nth(1).getByTestId('capability-data').innerText(), v.locale === 'en' ? 'Cached data' : '快取資料')
        assert.deepEqual(posts(calls), [])
      }, { 'GET /api/comparison-snapshot': route => route.fulfill({ json: ok(payload) }) })
    }
  })

  test(`J11 real Blob downloads bind displayed run and data ${label}`, { timeout: 30000 }, async () => {
    const data = report('download-run')
    await app.run('J11', v, async ({ page, origin, calls }) => {
      await page.goto(origin + `/analyze?coin=BTC&q=${encodeURIComponent(q)}&job=e2e-job-1`)
      await page.getByText(data.report.market_judgment, { exact: true }).waitFor()
      for (const [name, suffix] of [[c.report, '-report.md'], [c.evidence, '-evidence.json'], [c.log, '-execution-log.json']]) {
        const downloadPromise = page.waitForEvent('download')
        await page.getByRole('button', { name, exact: true }).first().click()
        const download = await downloadPromise
        assert.equal(await download.failure(), null)
        assert.equal(download.suggestedFilename(), `download-run${suffix}`)
        const body = await readFile(await download.path(), 'utf8')
        assert(body.length > 0)
        if (suffix === '-report.md') assert(body.includes(data.report.market_judgment))
        else if (suffix === '-evidence.json') assert.deepEqual(JSON.parse(body), data.evidence)
        else {
          const payload = JSON.parse(body)
          assert.equal(payload.execution.run_id, data.execution.run_id)
          assert.deepEqual(payload.events, data.execution_log)
        }
      }
      const execution = page.getByRole('button', { name: /View run details|看執行過程/, exact: true })
      await execution.first().click()
      assert.equal(await page.locator('#evidence-list').getAttribute('open'), '')
      await page.locator('#evidence-list').getByText(`run_id: ${data.execution.run_id}`, { exact: true }).first().waitFor()
      assert.deepEqual(posts(calls), [])
    }, { 'GET /api/analysis-job': route => route.fulfill({ json: job('completed', q, data) }) })
  })

  test(`J12 source visibility, language hit and helper ${label}`, { timeout: 30000 }, async () => {
    await app.run('J12', v, async ({ page, origin, calls, artifactDir }) => {
      await home(page, origin)
      const summary = page.locator('.source-freshness-summary')
      const sourceBox = await summary.boundingBox()
      const topBox = await page.locator('.hermes-topbar').boundingBox()
      assert(sourceBox.y >= topBox.y + topBox.height - 1, 'source card must not be covered by top bar')
      const language = page.getByRole('button', { name: /Switch language|切換語言/, exact: true })
      assert.equal(await language.evaluate(e => { const r = e.getBoundingClientRect(); return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)?.closest('button') === e }), true, 'language button center is unobstructed')
      const before = await summary.locator('h2').textContent()
      await language.click()
      await page.waitForFunction(previous => document.querySelector('.source-freshness-summary h2')?.textContent !== previous, before)
      const helper = page.getByRole('button', { name: '點點助手', exact: true })
      await helper.click()
      await page.getByRole('dialog', { name: '點點導覽' }).waitFor()
      await page.keyboard.press('Escape')
      await page.getByRole('dialog').waitFor({ state: 'detached' })
      await focused(helper)
      const currentCopy = copy(v.locale === 'en' ? 'zh-TW' : 'en')
      const task = page.getByRole('textbox', { name: currentCopy.task, exact: true })
      await task.focus()
      let reached = false
      for (let step = 0; step < 12; step++) {
        await page.keyboard.press('Tab')
        reached = await page.getByRole('button', { name: currentCopy.submit, exact: true }).evaluate(e => e === document.activeElement)
        if (reached) break
      }
      assert.equal(reached, true, 'keyboard reaches the current task submit control')
      const box = await page.getByRole('button', { name: currentCopy.submit, exact: true }).boundingBox()
      assert(box.y >= 0 && box.y + box.height <= v.height, 'keyboard scroll keeps submit visible')
      await page.screenshot({ path: new URL(`representative-${v.locale}-${v.width}.png`, artifactDir).pathname })
      assert.deepEqual(posts(calls), [])
    })
  })
}


test('J12 system motion preferences preserve real navigation and helper interaction', { timeout: 30000 }, async () => {
  for (const motion of ['no-preference', 'reduce']) {
    await app.run(`J12-motion-${motion}`, { locale: 'en', width: 390, height: 844, motion }, async ({ page, origin, calls }) => {
      await page.goto(origin + '/')
      await page.locator('.source-freshness-summary dl').waitFor()
      assert.equal(await page.evaluate(() => matchMedia('(prefers-reduced-motion: reduce)').matches), motion === 'reduce')
      assert.equal(await page.locator('html').getAttribute('data-reduced-motion') !== null, motion === 'reduce')
      assert.equal(await page.locator('.hermes-boot-layer').first().evaluate(e => getComputedStyle(e).transitionDuration), motion === 'reduce' ? '0s' : '0.5s')
      await mobileMenuKeyboard(page, '.hermes-rail-nav-trigger', '#home-navigation')
      const helper = page.getByRole('button', { name: '點點助手', exact: true })
      await helper.click()
      await page.getByRole('dialog', { name: '點點導覽' }).waitFor()
      await page.keyboard.press('Escape')
      await page.getByRole('dialog').waitFor({ state: 'detached' })
      await focused(helper)
      assert.deepEqual(posts(calls), [])
    })
  }
})
