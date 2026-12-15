import assert from 'node:assert/strict'
import { once } from 'node:events'
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { createFullWebServer } from './gcp-full-server.mjs'

const backend = 'https://private-api-example-de.a.run.app'
const audienceToken = audience => 'test.' + Buffer.from(JSON.stringify({
  aud: audience,
  exp: Math.floor(Date.now() / 1000) + 300,
})).toString('base64url') + '.signature'

async function start(t, { identityAudience = backend, upstream } = {}) {
  const root = await mkdtemp(join(tmpdir(), 'trustforge-gcp-full-test-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  await mkdir(join(root, 'assets'))
  await writeFile(join(root, 'assets', 'app.js'), 'application')
  await writeFile(join(root, 'index.html'), '<h1>TrustForge</h1>')
  const requests = []
  const mockFetch = async (url, options) => {
    requests.push({ url, ...options })
    if (url.hostname === 'metadata.google.internal') {
      return new Response(audienceToken(identityAudience), { headers: { 'Metadata-Flavor': 'Google' } })
    }
    return upstream ? upstream(url, options) : Response.json({ path: url.pathname, method: options.method })
  }
  const server = createFullWebServer({ backend, root, fetchRequest: mockFetch })
  server.listen(0, '127.0.0.1')
  t.after(() => new Promise((resolve, reject) => server.close(error => error ? reject(error) : resolve())))
  await once(server, 'listening')
  return { requests, url: `http://127.0.0.1:${server.address().port}` }
}

test('BYOK key forwarded only on three exact POST paths, with unmodified Origin and explicit length', async t => {
  const { requests, url } = await start(t)
  const key = 'synthetic-canary-credential-1234567890'
  const paths = ['/api/byok/models', '/api/byok/test', '/api/byok/narrative']
  for (const path of paths) {
    const response = await fetch(url + path, { method: 'POST', body: '{}', headers: {
      'Content-Type': 'application/json', Origin: 'https://trustforge.example', 'X-TrustForge-Provider-Key': key,
    } })
    assert.equal(response.status, 200)
    const upstream = requests.at(-1)
    assert.equal(upstream.headers.get('x-trustforge-provider-key'), key)
    assert.equal(upstream.headers.get('origin'), 'https://trustforge.example')
    assert.equal(upstream.headers.get('content-length'), '2')
    assert.equal(response.headers.get('cache-control'), 'no-store')
  }
  for (const [path, method] of [
    ['/api/byok/providers', 'GET'], ['/api/byok/models', 'GET'], ['/api/byok/models?x=1', 'POST'],
    ['/api/byok/models/', 'POST'], ['/api/admin/config', 'POST'], ['/api/analysis-question', 'POST'],
    ['/api/byok/narrative-extra', 'POST'],
  ]) {
    await fetch(url + path, { method, ...(method === 'POST' ? { body: '{}' } : {}), headers: { 'X-TrustForge-Provider-Key': key } })
    assert.equal(requests.at(-1).headers.get('x-trustforge-provider-key'), null)
  }
})

test('forwards x-admin-token and defaults x-forwarded-proto to https without leaking sensitive headers', async t => {
  const { requests, url } = await start(t)
  const adminToken = ['unit', 'test', 'admin', 'token', '0123456789abcdef'].join('-')
  const result = await fetch(url + '/api/admin/whale-alert', {
    method: 'POST',
    body: JSON.stringify({ action: 'clear' }),
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
      Origin: 'https://trustforge.example',
      'X-Admin-Token': adminToken,
      'X-Forwarded-Proto': 'https',
      Authorization: 'Bearer spoofed-browser-value',
      Cookie: 'session=spoofed',
      'X-Serverless-Authorization': 'Bearer spoofed',
      'X-Forwarded-Host': 'spoofed.example',
      'X-Forwarded-For': '203.0.113.99',
      Connection: 'keep-alive',
    },
  })
  assert.equal(result.status, 200)
  assert.deepEqual(await result.json(), { path: '/api/admin/whale-alert', method: 'POST' })
  const [, proxy] = requests
  assert.equal(proxy.url.origin, backend)
  assert.equal(proxy.url.pathname, '/api/admin/whale-alert')
  assert.equal(proxy.headers.get('x-admin-token'), adminToken)
  assert.equal(proxy.headers.get('x-forwarded-proto'), 'https')
  assert.equal(proxy.headers.get('origin'), 'https://trustforge.example')
  assert.match(proxy.headers.get('x-serverless-authorization'), /^Bearer test\./)
  assert.notEqual(proxy.headers.get('x-serverless-authorization'), 'Bearer spoofed')
  assert.equal(proxy.headers.get('cookie'), null)
  assert.equal(proxy.headers.get('authorization'), null)
  assert.equal(proxy.headers.get('x-forwarded-host'), null)
  assert.equal(proxy.headers.get('x-real-ip'), '203.0.113.99')
  assert.equal(proxy.headers.get('x-forwarded-for'), null)
  assert.equal(proxy.headers.get('connection'), null)
  assert.notEqual(proxy.headers.get('host'), new URL(url).host)
})

test('forwards the formal scope cookie and Idempotency-Key, Set-Cookie and a trusted last-hop client IP', async t => {
  const issued = '__Host-tf_formal_scope=tfcs1.v1.abc.signature; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000; Secure'
  const { requests, url } = await start(t, {
    upstream: () => new Response(JSON.stringify({ ok: false }), {
      status: 428,
      headers: { 'Content-Type': 'application/json', 'Set-Cookie': issued, 'Retry-After': '60', 'Idempotency-Replayed': 'true' },
    }),
  })
  const response = await fetch(url + '/api/analysis-question', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Idempotency-Key': 'tf1.202607.ABCDEFGHIJKLMNOPQRSTUV',
      Cookie: '__Host-tf_formal_scope=tfcs1.v1.abc.signature; trustforge_hermes_locale=zh-TW; unrelated=secret',
      'X-Forwarded-For': '203.0.113.99, 198.51.100.7',
      'X-Real-IP': '192.0.2.55',
    },
    body: '{}',
  })
  assert.equal(response.status, 428)
  assert.deepEqual(response.headers.getSetCookie(), [issued])
  assert.equal(response.headers.get('retry-after'), '60')
  assert.equal(response.headers.get('idempotency-replayed'), 'true')
  const upstream = requests.filter(request => request.url.hostname !== 'metadata.google.internal').at(-1)
  assert.equal(upstream.headers.get('cookie'), '__Host-tf_formal_scope=tfcs1.v1.abc.signature')
  assert.equal(upstream.headers.get('idempotency-key'), 'tf1.202607.ABCDEFGHIJKLMNOPQRSTUV')
  assert.equal(upstream.headers.get('x-real-ip'), '198.51.100.7')
  assert.equal(upstream.headers.get('x-forwarded-for'), null)
})

test('normalizes inbound x-forwarded-proto to the first http/https value and rejects spoofed schemes', async t => {
  const { requests, url } = await start(t)
  const cases = [
    ['https', 'https'],
    ['HTTPS', 'https'],
    ['https, https', 'https'],
    ['http', 'http'],
    ['https, http', 'http'],
    ['http, https', 'http'],
    ['ftp', 'http'],
    ['javascript:alert(1)', 'http'],
    ['https://evil.example', 'http'],
    ['', 'http'],
    ['   ', 'http'],
  ]
  for (const [inbound] of cases) {
    const result = await fetch(url + '/api/admin/cmc', {
      method: 'POST',
      body: JSON.stringify({ action: 'test' }),
      headers: { 'Content-Type': 'application/json', 'X-Forwarded-Proto': inbound },
    })
    assert.equal(result.status, 200)
  }
  const proxyCalls = requests.filter(request => request.url.hostname !== 'metadata.google.internal')
  assert.deepEqual(
    proxyCalls.map(request => request.headers.get('x-forwarded-proto')),
    cases.map(([, expected]) => expected),
  )
})

test('fails closed to http when x-forwarded-proto is absent and forwards x-admin-token on GET /api/admin/cmc', async t => {
  const { requests, url } = await start(t)
  const adminToken = ['unit', 'test', 'admin', 'token', '0123456789abcdef'].join('-')
  const result = await fetch(url + '/api/admin/cmc', {
    headers: { 'X-Admin-Token': adminToken },
  })
  assert.equal(result.status, 200)
  const [, proxy] = requests
  assert.equal(proxy.url.pathname, '/api/admin/cmc')
  assert.equal(proxy.headers.get('x-admin-token'), adminToken)
  assert.equal(proxy.headers.get('x-forwarded-proto'), 'http')
})

test('forwards GET query and custom run headers on the full /api surface', async t => {
  const { requests, url } = await start(t)
  const result = await fetch(url + '/api/overview?coin=BTC&days=7', {
    headers: { 'X-TrustForge-Run-Id': 'run-1565', 'X-Requested-With': 'XMLHttpRequest' },
  })
  assert.equal(result.status, 200)
  assert.equal(requests[1].url.pathname, '/api/overview')
  assert.equal(requests[1].url.search, '?coin=BTC&days=7')
  assert.equal(requests[1].headers.get('x-trustforge-run-id'), 'run-1565')
  assert.equal(requests[1].headers.get('x-requested-with'), 'XMLHttpRequest')
  assert.equal(requests[1].headers.get('x-admin-token'), null)
})

test('oversized bodies and identity failures fail closed without calling the private API', async t => {
  const { requests, url } = await start(t)
  const large = 'x'.repeat(1024 * 1024 + 1)
  const oversized = await fetch(url + '/api/admin/cmc', {
    method: 'POST',
    body: large,
    headers: { 'Content-Type': 'application/json', 'X-Admin-Token': 'token' },
  })
  assert.equal(oversized.status, 413)
  assert.equal(requests.length, 0)

  const wrong = await start(t, { identityAudience: 'https://other.run.app' })
  const denied = await fetch(wrong.url + '/api/admin/whale-alert', {
    headers: { 'X-Admin-Token': 'token' },
  })
  assert.equal(denied.status, 502)
  assert.deepEqual(await denied.json(), { error: 'upstream_unavailable' })
  assert.equal(wrong.requests.length, 1)
})

test('serves the SPA and immutable assets without obtaining identity', async t => {
  const { requests, url } = await start(t)
  const home = await fetch(url + '/')
  assert.equal(home.status, 200)
  assert.match(await home.text(), /TrustForge/)
  const route = await fetch(url + '/settings')
  assert.equal(route.status, 200)
  assert.match(await route.text(), /TrustForge/)
  const asset = await fetch(url + '/assets/app.js', { method: 'HEAD' })
  assert.equal(asset.status, 200)
  assert.match(asset.headers.get('cache-control'), /immutable/)
  assert.equal((await fetch(url + '/assets/missing.js')).status, 404)
  assert.equal(requests.length, 0)
})

test('accepts only a canonical Cloud Run HTTPS origin', () => {
  for (const origin of [backend + '/', backend + '/path', 'http://private-api.run.app', 'https://api.run.app.example.com']) {
    assert.throws(() => createFullWebServer({ backend: origin }), /Cloud Run HTTPS/)
  }
})
