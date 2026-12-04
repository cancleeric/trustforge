import assert from 'node:assert/strict'
import { once } from 'node:events'
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { createManualWebServer } from './gcp-server.mjs'

const backend = 'https://private-api-example-de.a.run.app'
const audienceToken = audience => 'test.' + Buffer.from(JSON.stringify({
  aud: audience,
  exp: Math.floor(Date.now() / 1000) + 300,
})).toString('base64url') + '.signature'

async function start(t, { identityAudience = backend, upstream } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'trustforge-gcp-test-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  await mkdir(join(root, 'assets'))
  await writeFile(join(root, 'assets', 'app.js'), 'application')
  await writeFile(join(root, 'index.html'), '<h1>Manual TrustForge</h1>')
  const requests = []
  const mockFetch = async (url, options) => {
    requests.push({ url, ...options })
    if (url.hostname === 'metadata.google.internal') {
      return new Response(audienceToken(identityAudience), { headers: { 'Metadata-Flavor': 'Google' } })
    }
    return upstream ? upstream(url, options) : Response.json({ path: url.pathname }, {
      status: options.method === 'POST' ? 201 : 200,
      headers: { 'Set-Cookie': 'sensitive=example' },
    })
  }
  const server = createManualWebServer({ backend, root, fetchRequest: mockFetch })
  server.listen(0, '127.0.0.1')
  t.after(() => new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve())))
  await once(server, 'listening')
  return { requests, url: `http://127.0.0.1:${server.address().port}` }
}

test('targets the private service and forwards only the request contract', async t => {
  const { requests, url } = await start(t)
  const origin = 'https://web.example'
  const result = await fetch(url + '/api/manual/runs', {
    method: 'POST',
    body: '{"coin":"BTC"}',
    headers: {
      'Content-Type': 'application/json',
      Origin: origin,
      'Sec-Fetch-Site': 'same-origin',
      Authorization: 'Bearer browser-value',
      'X-Serverless-Authorization': 'Bearer browser-value',
      'X-Forwarded-Host': 'untrusted.example',
      Cookie: 'session=example',
    },
  })
  assert.equal(result.status, 201)
  assert.deepEqual(await result.json(), { path: '/api/manual/runs' })
  assert.equal(result.headers.get('set-cookie'), null)
  assert.equal(result.headers.get('cache-control'), 'no-store')
  const [identity, proxy] = requests
  assert.equal(identity.url.searchParams.get('audience'), backend)
  assert.equal(identity.headers['Metadata-Flavor'], 'Google')
  assert.equal(identity.redirect, 'error')
  assert.equal(proxy.url.origin, backend)
  assert.equal(proxy.redirect, 'error')
  assert.match(proxy.headers.get('x-serverless-authorization'), /^Bearer test\./)
  assert.equal(proxy.headers.get('origin'), origin)
  assert.equal(proxy.headers.get('sec-fetch-site'), 'same-origin')
  for (const name of ['authorization', 'cookie', 'x-forwarded-host']) {
    assert.equal(proxy.headers.get(name), null)
  }
  assert.equal(proxy.body.toString(), '{"coin":"BTC"}')
})

test('reuses one identity fetch across concurrent reads and preserves CLI requests without Origin', async t => {
  const { requests, url } = await start(t)
  const id = '90e5c137-0df6-4861-9359-da38fa091810'
  const paths = ['/health', '/api/capabilities', '/api/manual/runs/result']
  await Promise.all(paths.map(async path => {
    const headers = path.endsWith('/result') ? { 'X-TrustForge-Run-Id': id } : {}
    const result = await fetch(url + path, { headers })
    assert.equal(result.status, 200)
    assert.equal((await result.json()).path, path)
  }))
  const [identity, ...reads] = requests
  assert.equal(identity.url.hostname, 'metadata.google.internal')
  assert.equal(reads.length, 3)
  assert.ok(reads.every(read => read.url.origin === backend && !read.headers.has('origin')))
  const resultRequest = reads.find(read => read.url.pathname.endsWith('/result'))
  assert.equal(resultRequest.headers.get('x-trustforge-run-id'), id)
  assert.ok(!resultRequest.url.href.includes(id))
})

test('disallowed methods, paths and oversized bodies never call identity or API', async t => {
  const { requests, url } = await start(t)
  for (const path of ['/api', '/api/admin', '/api/manual/runs/not-a-uuid', '/health?probe=other']) {
    assert.equal((await fetch(url + path)).status, 404)
  }
  assert.equal((await fetch(url + '/api/manual/runs/result')).status, 400)
  assert.equal((await fetch(url + '/api/manual/runs', { method: 'DELETE' })).status, 404)
  const headers = { 'Content-Type': 'application/json' }
  const large = 'x'.repeat(128 * 1024 + 1)
  assert.equal((await fetch(url + '/api/manual/runs', { method: 'POST', body: large, headers })).status, 413)
  const chunked = new ReadableStream({ start(controller) {
    controller.enqueue(Buffer.from(large))
    controller.close()
  } })
  assert.equal((await fetch(url + '/api/manual/runs', {
    method: 'POST', body: chunked, duplex: 'half', headers,
  })).status, 413)
  assert.equal(requests.length, 0)
})

test('invalid audience or non-JSON upstream errors fail closed', async t => {
  const wrong = await start(t, { identityAudience: 'https://other.run.app' })
  const denied = await fetch(wrong.url + '/health')
  assert.equal(denied.status, 502)
  assert.deepEqual(await denied.json(), { error: 'upstream_unavailable' })
  assert.equal(wrong.requests.length, 1)

  const broken = await start(t, { upstream: () => new Response('<html>upstream</html>', { status: 403 }) })
  const error = await fetch(broken.url + '/health')
  assert.equal(error.status, 502)
  assert.deepEqual(await error.json(), { error: 'upstream_unavailable' })
})

test('an empty upstream overload response keeps the 503 status without exposing upstream data', async t => {
  const { url } = await start(t, { upstream: () => new Response(null, { status: 503 }) })
  const response = await fetch(url + '/health')
  assert.equal(response.status, 503)
  assert.deepEqual(await response.json(), { error: 'upstream_unavailable' })
})

test('serves the UI and immutable assets without obtaining identity', async t => {
  const { requests, url } = await start(t)
  const home = await fetch(url + '/')
  assert.equal(home.status, 200)
  assert.equal(home.headers.get('cache-control'), 'no-store')
  assert.match(await home.text(), /Manual TrustForge/)

  const csp = home.headers.get('content-security-policy')
  const directives = csp.split('; ')
  assert.ok(directives.includes("default-src 'none'"))
  assert.ok(directives.includes("script-src 'self'"))
  assert.ok(directives.includes("style-src 'self' https://fonts.googleapis.com"))
  assert.ok(directives.includes('font-src https://fonts.gstatic.com'))
  assert.ok(directives.includes("connect-src 'self'"))
  assert.ok(directives.includes("frame-ancestors 'none'"))
  const permissions = home.headers.get('permissions-policy')
  for (const permission of ['camera', 'microphone', 'geolocation', 'payment', 'usb']) {
    assert.ok(permissions.split(', ').includes(permission + '=()'))
  }

  const asset = await fetch(url + '/assets/app.js', { method: 'HEAD' })
  assert.equal(asset.status, 200)
  assert.match(asset.headers.get('cache-control'), /immutable/)
  assert.equal(await asset.text(), '')
  const missing = await fetch(url + '/assets/missing.js')
  assert.equal(missing.status, 404)
  assert.deepEqual(await missing.json(), { error: 'not_found' })
  const apiHead = await fetch(url + '/health', { method: 'HEAD' })
  assert.equal(apiHead.status, 404)
  assert.equal(await apiHead.text(), '')
  for (const response of [asset, missing, apiHead]) {
    assert.equal(response.headers.get('content-security-policy'), csp)
    assert.equal(response.headers.get('permissions-policy'), permissions)
    assert.equal(response.headers.get('x-content-type-options'), 'nosniff')
  }
  assert.equal(requests.length, 0)
})

test('accepts only a canonical Cloud Run HTTPS origin', () => {
  for (const origin of [backend + '/', backend + '/path', backend + ':443',
    'http://private-api.run.app', 'https://api.run.app.example.com', 'https://user@api.run.app']) {
    assert.throws(() => createManualWebServer({ backend: origin }), /Cloud Run HTTPS/)
  }
})
