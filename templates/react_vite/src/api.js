// The platform owns this file (Phase 27.8). One place that talks to the
// backend, so generated components never hard-code a host or a port.
//
// Paths are relative ('/api/...'): in development Vite proxies them to the
// Python backend, and in production the same origin serves both. A component
// that fetches 'http://localhost:8000/...' breaks the moment the app is
// served from anywhere else, which is why this exists.
//
// A call resolves to the parsed JSON body. Components written in the axios
// idiom read `res.data` instead, and that used to be `undefined`: row 7's
// board (`3fd11359`) stored every task and listed none, and 3 of the 4
// full-stack builds had it. So the body also answers `.data` with itself,
// hidden from JSON, spread and Object.keys, and never over a real `data`
// field: both idioms are now correct. The same build called `api.patch`,
// which did not exist, so every verb a model reaches for is here.

const BASE = '/api'

function withData(body) {
  if (body !== null && typeof body === 'object'
      && !Object.prototype.hasOwnProperty.call(body, 'data')) {
    Object.defineProperty(body, 'data', { value: body, enumerable: false })
  }
  return body
}

async function request(path, options = {}) {
  const response = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  })
  if (!response.ok) {
    const detail = await response.text().catch(() => '')
    throw new Error(`${response.status} ${response.statusText}${detail ? `: ${detail}` : ''}`)
  }
  if (response.status === 204) return null
  return withData(await response.json())
}

const send = (method) => (path, body) =>
  request(path, { method, body: JSON.stringify(body) })

export const api = {
  get: (path) => request(path),
  post: send('POST'),
  put: send('PUT'),
  patch: send('PATCH'),
  del: (path) => request(path, { method: 'DELETE' }),
  delete: (path) => request(path, { method: 'DELETE' }),
}

export default api
