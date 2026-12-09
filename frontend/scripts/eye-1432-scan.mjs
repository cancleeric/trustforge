import { mkdir, writeFile } from 'node:fs/promises'
import { chromium } from 'playwright'

const base = process.env.EYE_BASE ?? 'http://127.0.0.1:5199'
const outDir = new URL('../../out/eye-1432/', import.meta.url)
const failures = []
const notes = []

const scenarios = [
  { name: 'dashboard-home', path: '/' },
  { name: 'analyze-sample', path: '/?workspace=analyze&coin=BTC&sample=1' },
]
const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'mobile', width: 390, height: 844 },
]

await mkdir(outDir, { recursive: true })
const browser = await chromium.launch()
try {
  for (const vp of viewports) {
    for (const sc of scenarios) {
      const context = await browser.newContext({ viewport: { width: vp.width, height: vp.height } })
      await context.addCookies([{ name: 'trustforge_hermes_onboarding_v1', value: 'done', url: base }, { name: 'diandian_onboarding_done', value: '1', url: base }])
      const page = await context.newPage()
      const errors = []
      page.on('pageerror', (e) => errors.push(String(e)))
      page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()) })
      await page.goto(`${base}${sc.path}`, { waitUntil: 'domcontentloaded', timeout: 45000 }).catch((e) => failures.push(`${sc.name}/${vp.name}: navigation failed ${e}`))
      await page.waitForTimeout(9000)

      // Duplicate-score probe (#1432 AC3): collect visible elements whose text
      // is exactly a 0-100 integer score-like token, with their testids.
      const scoreHits = await page.evaluate(() => {
        const hits = []
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
        let node
        while ((node = walker.nextNode())) {
          const text = node.textContent.trim()
          if (!/^\d{1,3}(\.\d+)?%?$/.test(text)) continue
          const el = node.parentElement
          if (!el) continue
          const rect = el.getBoundingClientRect()
          if (rect.width === 0 || rect.height === 0) continue
          const style = getComputedStyle(el)
          if (style.visibility === 'hidden' || style.display === 'none') continue
          const testid = el.closest('[data-testid]')?.getAttribute('data-testid') ?? '(no-testid)'
          hits.push({ text, testid, x: Math.round(rect.x), y: Math.round(rect.y) })
        }
        return hits
      })

      const overflowX = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      if (overflowX > 1) failures.push(`${sc.name}/${vp.name}: horizontal overflow ${overflowX}px`)
      if (errors.length) notes.push(`${sc.name}/${vp.name}: console errors: ${errors.slice(0, 3).join(' | ')}`)

      await page.screenshot({ path: new URL(`${sc.name}-${vp.name}.png`, outDir).pathname, fullPage: false })
      notes.push(`${sc.name}/${vp.name}: score-like tokens → ${JSON.stringify(scoreHits.slice(0, 20))}`)
      await context.close()
    }
  }
} finally {
  await browser.close()
}

await writeFile(new URL('eye-notes.json', outDir), JSON.stringify({ failures, notes }, null, 2))
console.log('FAILURES:', JSON.stringify(failures, null, 2))
console.log('NOTES:', JSON.stringify(notes, null, 2))
