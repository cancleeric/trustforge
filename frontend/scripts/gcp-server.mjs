import { readFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { extname, join } from 'node:path'
import { pathToFileURL } from 'node:url'

const maxBody = 128 * 1024
const maxResponse = 1024 * 1024
const metadataEndpoint = 'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity'
const cloudRunOrigin = /^https:\/\/(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+run\.app$/
const resultPath = '/api/manual/runs/result'
const runIdHeader = 'x-trustforge-run-id'
const runIdPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/
const contentSecurityPolicy = [
  "default-src 'none'",
  "script-src 'self'",
  "style-src 'self' https://fonts.googleapis.com",
  "font-src https://fonts.gstatic.com",
  "connect-src 'self'",
  "img-src 'self'",
  "base-uri 'none'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join('; ')
const permissionsPolicy = 'camera=(), microphone=(), geolocation=(), payment=(), usb=()'
const mimeTypes = {
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
  '.js': 'text/javascript; charset=utf-8',
  '.png': 'image/png',
  '.svg': 'image/svg+xml',
  '.txt': 'text/plain; charset=utf-8',
  '.woff2': 'font/woff2',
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

async function proxyRequest(request, response, path, backend, getToken, fetchRequest) {
  const allowed = request.method === 'GET'
    && (path === '/health' || path === '/api/capabilities' || path === resultPath)
  const submit = request.method === 'POST' && path === '/api/manual/runs'
  if (!allowed && !submit) return sendJson(response, 404, 'not_found')

  const headers = new Headers({ Accept: 'application/json' })
  if (path === resultPath) {
    const runId = request.headers[runIdHeader]
    if (!runIdPattern.test(runId ?? '')) return sendJson(response, 400, 'invalid_run_id')
    headers.set(runIdHeader, runId)
  }
  let body
  if (submit) {
    const contentType = request.headers['content-type'] ?? ''
    if (contentType.split(';', 1)[0].trim().toLowerCase() !== 'application/json') {
      return sendJson(response, 415, 'unsupported_media_type')
    }
    headers.set('Content-Type', contentType)
    for (const name of ['origin', 'sec-fetch-site']) {
      const value = request.headers[name]
      if (value !== undefined) headers.set(name, value)
    }
    if (!(Number(request.headers['content-length']) > maxBody)) {
      body = await readBounded(request.iterator({ destroyOnReturn: false }), maxBody)
    }
    if (!body) {
      response.setHeader('Connection', 'close')
      return sendJson(response, 413, 'payload_too_large')
    }
  }

  headers.set('X-Serverless-Authorization', `Bearer ${await getToken()}`)
  const upstream = await fetchRequest(new URL(path, backend), {
    method: request.method,
    headers,
    body,
    redirect: 'error',
    signal: AbortSignal.timeout(25_000),
  })
  const type = upstream.headers.get('content-type') ?? ''
  if (!/^application\/json(?:\s*;|$)/i.test(type)) {
    await upstream.body?.cancel()
    return sendJson(response, upstream.status === 503 ? 503 : 502, 'upstream_unavailable')
  }
  const payload = upstream.body && await readBounded(upstream.body, maxResponse)
  if (!payload) return sendJson(response, 502, 'upstream_unavailable')
  response.writeHead(upstream.status, { 'Content-Type': 'application/json; charset=utf-8' })
  response.end(payload)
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

export function createManualWebServer({ backend, root, fetchRequest = fetch }) {
  if (!cloudRunOrigin.test(backend ?? '')) throw new Error('A Cloud Run HTTPS BACKEND_URL is required')
  const getToken = createTokenProvider(backend, fetchRequest)
  return createServer({
    requestTimeout: 15_000,
    headersTimeout: 10_000,
    connectionsCheckingInterval: 1_000,
  }, async (request, response) => {
    response.setHeader('Cache-Control', 'no-store')
    response.setHeader('X-Content-Type-Options', 'nosniff')
    response.setHeader('Referrer-Policy', 'no-referrer')
    response.setHeader('X-Frame-Options', 'DENY')
    response.setHeader('Content-Security-Policy', contentSecurityPolicy)
    response.setHeader('Permissions-Policy', permissionsPolicy)
    const [path, query] = request.url.split('?', 2)
    try {
      if (path === '/health' || path === '/api' || path.startsWith('/api/')) {
        if (query !== undefined) return sendJson(response, 404, 'not_found')
        return await proxyRequest(request, response, path, backend, getToken, fetchRequest)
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
  const server = createManualWebServer({ backend: process.env.BACKEND_URL, root: '/app/dist' })
  server.listen(port, '0.0.0.0')
}
