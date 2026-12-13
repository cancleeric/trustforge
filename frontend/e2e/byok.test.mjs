// Bounded native UI acceptance with synthetic API responses; no external network.
import assert from 'node:assert/strict'
import { mkdir } from 'node:fs/promises'
import test from 'node:test'
import { createServer } from 'vite'
import { chromium } from 'playwright'

test('desktop/mobile drawer and Settings complete three-provider mock interpretation without storage', { timeout: 90000 }, async () => {
  const vite = await createServer({ root: new URL('..', import.meta.url).pathname, server: { host: '127.0.0.1', port: 0 } })
  await vite.listen()
  const origin = `http://127.0.0.1:${vite.httpServer.address().port}`
  const browser = await chromium.launch({ headless: true })
  try {
    for (const width of [1440, 390]) {
      const context = await browser.newContext({ viewport: { width, height: 900 } })
      await context.addCookies([
        { name: 'trustforge_hermes_locale', value: 'en', url: origin },
        { name: 'diandian_onboarding_done', value: '1', url: origin },
      ])
      const calls = []
      let rejectNarrativeOnce = true
      await context.route('**/*', async route => {
        const request = route.request()
        const url = new URL(request.url())
        if (url.origin !== origin) return route.abort()
        if (!url.pathname.startsWith('/api/')) return route.continue()
        if (!url.pathname.startsWith('/api/byok/')) return route.fulfill({ status: 503, json: { error: { code: 'offline_mock' } } })
        const action = url.pathname.split('/').at(-1)
        if (action === 'providers') return route.fulfill({ json: { data: { enabled: true, providers: [
          { id: 'deepseek', origin: 'https://api.deepseek.com' }, { id: 'openai', origin: 'https://api.openai.com' },
          { id: 'openrouter', origin: 'https://openrouter.ai' },
        ] } } })
        const body = request.postDataJSON()
        assert.equal(request.headers()['x-trustforge-provider-key'], 'synthetic-browser-canary-1234567890')
        assert.equal(JSON.stringify(body).includes('synthetic-browser-canary'), false)
        calls.push({ action, body })
        if (action === 'narrative' && rejectNarrativeOnce) {
          rejectNarrativeOnce = false
          return route.fulfill({ status: 502, json: { error: { code: 'provider_unavailable' } } })
        }
        return route.fulfill({ json: { data: action === 'narrative' ? {
          provider: body.provider, requested_model: body.model, returned_model: body.model,
          text: '<script>Plain mock interpretation</script>', usage: null, usage_status: 'unknown', context_origin: 'general_question',
        } : { models: [{ id: 'mock-chat-model', label: 'mock-chat-model' }], model_access: 'not_tested' } } })
      })
      const page = await context.newPage()
      page.setDefaultTimeout(7000)
      await page.goto(origin + '/?qa=1&reducedMotion=1')
      const entry = page.getByRole('button', { name: 'LLM interpretation', exact: true })
      if (width < 561) await page.locator('.hermes-rail-nav-trigger').click()
      await entry.click()
      const dialog = page.getByRole('dialog', { name: 'LLM interpretation', exact: true })
      await dialog.waitFor()
      await dialog.getByLabel('Provider', { exact: true }).waitFor().catch(async error => { throw new Error(error.message + '\n' + await dialog.innerText()) })
      for (const provider of ['deepseek', 'openai', 'openrouter']) {
        await dialog.getByLabel('Provider', { exact: true }).selectOption(provider)
        assert.equal(await dialog.getByLabel('API key (page memory only)').inputValue(), '')
        await dialog.getByLabel('API key (page memory only)').fill('synthetic-browser-canary-1234567890')
        await dialog.getByRole('button', { name: 'Verify key and load models' }).click()
        await dialog.getByRole('option', { name: 'mock-chat-model' }).waitFor({ state: 'attached' })
        await dialog.getByLabel('Model', { exact: true }).selectOption('mock-chat-model')
        await dialog.getByRole('button', { name: 'Test connection (no generation)' }).click()
        await dialog.getByText(/Connection\/key accepted/).waitFor()
        await dialog.getByLabel('Your question').fill('Explain the limits of this answer')
        assert.equal(await dialog.getByRole('button', { name: 'Send one interpretation' }).isEnabled(), false)
        await dialog.getByRole('checkbox', { name: /I consent/ }).check()
        await dialog.getByRole('button', { name: 'Send one interpretation' }).click()
        if (provider === 'deepseek') {
          await dialog.getByText('Provider unavailable. No automatic retry.').waitFor()
          assert.equal(await dialog.getByRole('checkbox', { name: /I consent/ }).isChecked(), false)
          assert.equal(await dialog.getByRole('button', { name: 'Send one interpretation' }).isEnabled(), false)
          assert.equal(calls.filter(c => c.action === 'narrative').length, 1)
          await dialog.getByRole('checkbox', { name: /I consent/ }).check()
          await dialog.getByRole('button', { name: 'Send one interpretation' }).click()
        }
        await dialog.getByText('<script>Plain mock interpretation</script>').waitFor()
        assert.equal(await dialog.locator('script').count(), 0)
      }
      assert.deepEqual(calls.filter(c => c.action === 'narrative').map(c => c.body.provider), ['deepseek', 'deepseek', 'openai', 'openrouter'])
      assert(calls.filter(c => c.action === 'narrative').every(c => c.body.confirm_paid === true))
      const storage = await page.evaluate(() => JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)]))
      assert.equal(storage.includes('synthetic-browser-canary'), false)
      assert.equal(storage.includes('Plain mock interpretation'), false)
      const box = await dialog.boundingBox()
      assert(box.width <= width && box.x >= -1)
      await mkdir(new URL('../../out/byok/', import.meta.url), { recursive: true })
      await page.screenshot({ path: new URL(`../../out/byok/mock-${width}.png`, import.meta.url).pathname })
      await dialog.getByRole('button', { name: 'Close', exact: true }).click()
      assert.equal(await entry.evaluate(el => document.activeElement === el), true)
      await entry.click()
      assert.equal(await dialog.getByLabel('API key (page memory only)').inputValue(), '')
      await page.keyboard.press('Escape')
      assert.equal(await entry.evaluate(el => document.activeElement === el), true)
      await page.goto(origin + '/settings')
      await page.getByRole('button', { name: /API/ }).click()
      await page.getByLabel('API key (page memory only)').waitFor()
      assert.equal(await page.getByLabel('API key (page memory only)').inputValue(), '')
      await context.close()
    }
  } finally {
    await browser.close()
    await vite.close()
  }
})
