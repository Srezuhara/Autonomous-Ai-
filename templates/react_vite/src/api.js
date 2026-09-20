// The platform owns this file (Phase 27.8). One place that talks to the
// backend, so generated components never hard-code a host or a port.
//
// Paths are relative ('/api/...'): in development Vite proxies them to the
// Python backend, and in production the same origin serves both. A component
// that fetches 'http://localhost:8000/...' breaks the moment the app is
// served from anywhere else, which is why this exists.

const BASE = '/api'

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
  return response.json()
}

export const api = {
  get: (path) => request(path),
  post: (path, body) => request(path, { method: 'POST', body: JSON.stringify(body) }),
  put: (path, body) => request(path, { method: 'PUT', body: JSON.stringify(body) }),
  del: (path) => request(path, { method: 'DELETE' }),
}

export default api
