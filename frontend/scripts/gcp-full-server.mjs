// TrustForge 完整產品前端 server（非 manual）：服務 App.tsx 靜態 build ＋ 通用
// /api/* 反向代理到私有後端（trustforge.web，53 API），保留 method/query/body。
// 與 gcp-server.mjs（manual 專用、白名單路徑）不同：本檔為完整產品，代理整個 /api。
import { readFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { extname, join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { isIP } from 'node:net'

const maxBody = 1024 * 1024
const maxResponse = 8 * 1024 * 1024
const metadataEndpoint = 'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity'
const cloudRunOrigin = /^https:\/\/(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+run\.app$/
const mimeTypes = {
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.map': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.webp': 'image/webp',
  '.svg': 'image/svg+xml',
  '.txt': 'text/plain; charset=utf-8',
  '.woff': 'font/woff',
  '.woff2': 'font/woff2',
  '.ttf': 'font/ttf',
}
// 只轉發安全的客戶端標頭到後端（不轉發 host/cookie/authorization 等）。
const FORWARD_REQ_HEADERS = ['content-type', 'accept', 'origin', 'sec-fetch-site', 'x-trustforge-run-id', 'x-requested-with', 'x-admin-token', 'idempotency-key']

const FORMAL_SCOPE_COOKIES = new Set(['__Host-tf_formal_scope', 'tf_formal_scope'])

// The public Web origin is the only browser-facing hop. Cloud Run appends the
// TCP peer it saw to X-Forwarded-For; user-supplied entries stay to its left.
// Take only that last valid entry and never forward an inbound X-Real-IP. The
// private API trusts this value only with TRUSTFORGE_TRUST_PROXY=1 and the
// Cloud Run managed-ingress opt-in.
function clientIp(request) {
  const raw = request.headers['x-forwarded-for']
  const values = (Array.isArray(raw) ? raw : [raw])
    .flatMap(value => typeof value === 'string' ? value.split(',') : [])
    .map(value => value.trim())
    .filter(Boolean)
  const last = values.at(-1)
  if (last && isIP(last)) return last
  const remote = String(request.socket?.remoteAddress ?? '').replace(/^::ffff:/, '')
  return isIP(remote) ? remote : ''
}

// Forward only the anonymous formal-run scope cookie. Other browser cookies
// (locale, sessions, unrelated product state) must not reach the private API.
function formalScopeCookie(request) {
  const raw = request.headers.cookie
  if (typeof raw !== 'string') return null
  const kept = []
  for (const part of raw.split(';')) {
    const separator = part.indexOf('=')
    if (separator <= 0) continue
    const name = part.slice(0, separator).trim()
    if (!FORMAL_SCOPE_COOKIES.has(name)) continue
    kept.push(`${name}=${part.slice(separator + 1).trim()}`)
  }
  return kept.length ? kept.join('; ') : null
}

// X-Forwarded-Proto 採 fail-closed：取最後一個非空值（最靠近可信邊界），
// 且所有非空值皆須為 https 才輸出 https；缺省、空值、多值含非 https 或非法值
// 一律輸出 http（後端 TRUST_PROXY=1 時對 /api/admin/* 回 426，不 fail-open）。
function forwardedProto(request) {
  const raw = request.headers['x-forwarded-proto']
  const values = (Array.isArray(raw) ? raw : [raw])
    .flatMap(value => typeof value === 'string' ? value.split(',') : [])
    .map(value => value.trim().toLowerCase())
    .filter(Boolean)
  return values.length > 0 && values.at(-1) === 'https' && values.every(value => value === 'https')
    ? 'https'
    : 'http'
}

function createTokenProvider(audience, fetchRequest) {
  const metadataUrl = new URL(metadataEndpoint)
  metadataUrl.searchParams.set('audience', audience)
  let cached
  let pending
  async function loadToken() {
    const response = await fetchRequest(metadataUrl, {
      headers: { 'Metadata-Flavor': 'Google' },
      redirect: 'error',
      signal: AbortSignal.timeout(3_000),
    })
    if (!response.ok || response.headers.get('Metadata-Flavor') !== 'Google') {
      throw new Error('Identity service unavailable')
    }
    const token = (await response.text()).trim()
    const segments = token.split('.')
    if (segments.length !== 3 || !segments.every(segment => /^[A-Za-z0-9_-]+$/.test(segment))) {
      throw new Error('Invalid identity response')
    }
    const claims = JSON.parse(Buffer.from(segments[1], 'base64url').toString('utf8'))
    const expires = claims.exp * 1000
    if (claims.aud !== audience || typeof claims.exp !== 'number'
      || !Number.isFinite(expires) || expires <= Date.now() + 60_000) {
      throw new Error('Identity has an invalid audience or expiration')
    }
    cached = { token, expires }
    return token
  }
  return async () => {
    if (cached && cached.expires > Date.now() + 60_000) return cached.token
    pending ??= loadToken().finally(() => { pending = undefined })
    return pending
  }
}

function sendJson(response, status, error) {
  response.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' })
  response.end(JSON.stringify({ error }))
}

async function readBounded(stream, limit) {
  const chunks = []
  let length = 0
  for await (const chunk of stream) {
    length += chunk.length
    if (length > limit) return null
    chunks.push(chunk)
  }
  return Buffer.concat(chunks, length)
}

// 通用反向代理：轉發任意 method 的 /api/*、/health、/healthz 到後端，保留 query。
async function proxyRequest(request, response, pathWithQuery, backend, getToken, fetchRequest) {
  const headers = new Headers({ Accept: request.headers['accept'] ?? 'application/json' })
  for (const name of FORWARD_REQ_HEADERS) {
    const value = request.headers[name]
    if (value !== undefined) headers.set(name, value)
  }
  const formalCookie = formalScopeCookie(request)
  if (formalCookie) headers.set('Cookie', formalCookie)
  const callerIp = clientIp(request)
  if (callerIp) headers.set('X-Real-IP', callerIp)
  const byokPost = request.method === 'POST' && ['/api/byok/models', '/api/byok/test', '/api/byok/narrative'].includes(pathWithQuery)
  if (byokPost) {
    const values = request.rawHeaders.filter((_, index) => index % 2 === 0)
      .filter(name => name.toLowerCase() === 'x-trustforge-provider-key')
    if (values.length !== 1) return sendJson(response, 400, 'invalid_request')
    headers.set('X-TrustForge-Provider-Key', request.headers['x-trustforge-provider-key'])
  }
  let body
  if (!['GET', 'HEAD'].includes(request.method)) {
    body = await readBounded(request.iterator({ destroyOnReturn: false }), maxBody)
    if (body === null) {
      response.setHeader('Connection', 'close')
      return sendJson(response, 413, 'payload_too_large')
    }
  }
  if (body !== undefined) headers.set('Content-Length', String(body.length))
  headers.set('X-Forwarded-Proto', forwardedProto(request))
  headers.set('X-Serverless-Authorization', `Bearer ${await getToken()}`)
  const upstream = await fetchRequest(new URL(pathWithQuery, backend), {
    method: request.method,
    headers,
    body,
    redirect: 'error',
    signal: AbortSignal.timeout(60_000),
  })
  const type = upstream.headers.get('content-type') ?? 'application/octet-stream'
  const payload = upstream.body && await readBounded(upstream.body, maxResponse)
  if (payload === null) return sendJson(response, 502, 'upstream_unavailable')
  const responseHeaders = { 'Content-Type': type }
  const setCookies = typeof upstream.headers.getSetCookie === 'function'
    ? upstream.headers.getSetCookie()
    : (upstream.headers.get('set-cookie') ? [upstream.headers.get('set-cookie')] : [])
  if (setCookies.length) responseHeaders['Set-Cookie'] = setCookies
  const retryAfter = upstream.headers.get('retry-after')
  if (retryAfter) responseHeaders['Retry-After'] = retryAfter
  const replayed = upstream.headers.get('idempotency-replayed')
  if (replayed) responseHeaders['Idempotency-Replayed'] = replayed
  response.writeHead(upstream.status, responseHeaders)
  response.end(payload ?? undefined)
}

async function serveStatic(request, response, path, root) {
  if (!['GET', 'HEAD'].includes(request.method)
    || !/^\/[A-Za-z0-9._/-]*$/.test(path)
    || path.includes('//') || path.split('/').some(segment => segment.startsWith('.'))) {
    return sendJson(response, 404, 'not_found')
  }
  let name = path === '/' ? 'index.html' : path.slice(1)
  let payload
  try {
    payload = await readFile(join(root, name))
  } catch (error) {
    if (!['ENOENT', 'ENOTDIR', 'EISDIR'].includes(error.code)) throw error
    // SPA fallback：非資產路徑回到 index.html（client-side routing）。
    if (path.startsWith('/assets/') || extname(path)) {
      return sendJson(response, 404, 'not_found')
    }
    name = 'index.html'
    payload = await readFile(join(root, name))
  }
  if (name.startsWith('assets/')) {
    response.setHeader('Cache-Control', 'public, max-age=31536000, immutable')
  }
  response.writeHead(200, {
    'Content-Type': mimeTypes[extname(name)] ?? 'application/octet-stream',
    'Content-Length': payload.length,
  })
  response.end(request.method === 'HEAD' ? undefined : payload)
}

export function createFullWebServer({ backend, root, fetchRequest = fetch }) {
  if (!cloudRunOrigin.test(backend ?? '')) throw new Error('A Cloud Run HTTPS BACKEND_URL is required')
  const getToken = createTokenProvider(backend, fetchRequest)
  return createServer({
    requestTimeout: 90_000,
    headersTimeout: 15_000,
    connectionsCheckingInterval: 1_000,
  }, async (request, response) => {
    response.setHeader('X-Content-Type-Options', 'nosniff')
    response.setHeader('Referrer-Policy', 'no-referrer')
    response.setHeader('X-Frame-Options', 'DENY')
    response.setHeader('Content-Security-Policy',
      "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
      + "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
      + "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
    response.setHeader('Permissions-Policy', 'geolocation=(), microphone=(), camera=(), payment=(), usb=()')
    response.setHeader('Cross-Origin-Opener-Policy', 'same-origin')
    const url = request.url
    const path = url.split('?', 1)[0]
    try {
      if (path === '/health' || path === '/healthz' || path === '/api' || path.startsWith('/api/')) {
        response.setHeader('Cache-Control', 'no-store')
        return await proxyRequest(request, response, url, backend, getToken, fetchRequest)
      }
      await serveStatic(request, response, path, root)
    } catch {
      if (!response.destroyed && !response.headersSent) {
        sendJson(response, 502, 'upstream_unavailable')
      }
    }
  })
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const port = Number(process.env.PORT ?? '8080')
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('Invalid PORT')
  const server = createFullWebServer({ backend: process.env.BACKEND_URL, root: '/app/dist' })
  server.listen(port, '0.0.0.0')
}
