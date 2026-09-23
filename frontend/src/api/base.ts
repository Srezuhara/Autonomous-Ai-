/**
 * Relative by default, so every request is same-origin.
 *
 * In dev, Vite proxies the API paths to the backend (see vite.config.ts); in
 * production the backend serves the built SPA from the same origin. Either way
 * the port and the `localhost` / `127.0.0.1` distinction stop mattering, and
 * CORS never enters the picture.
 *
 * `VITE_API_URL` still overrides it for the case where the two genuinely are
 * on different origins.
 *
 * Its own module so `client.ts` and `session.ts` can both use it without
 * importing each other.
 */
export const BASE_URL = (import.meta.env?.VITE_API_URL as string) ?? '';

/**
 * WebSocket URL for a path like `/ws/jobs/{id}`.
 *
 * A relative BASE_URL cannot be string-concatenated into a `ws://` URL — the
 * old code derived the host by stripping the scheme off BASE_URL, which now
 * yields an empty host and the unconnectable `ws:///ws/jobs/x`. When BASE_URL
 * is relative the host comes from the page; when it is absolute it comes from
 * BASE_URL, and the scheme follows whichever one supplied the host.
 */
export const WS_URL = (import.meta.env?.VITE_WS_URL as string) ?? '';

export function wsUrl(path: string): string {
  /*
   * `VITE_WS_URL` exists for one deployment and is required by it (Phase 34).
   * On Vercel the API is reached through rewrites, which make every HTTP call
   * same-origin — but a rewrite cannot carry a WebSocket upgrade. With
   * BASE_URL relative, the branches below take the host from the page, which
   * there is the Vercel domain, and the socket dials a host that does not
   * serve it. Set VITE_WS_URL to the API's own origin and the progress
   * stream connects directly to it, which is fine: the socket authenticates
   * from a bearer token in `Sec-WebSocket-Protocol`, never from a cookie, so
   * it does not need to be same-origin.
   *
   * Unset — dev, and any deployment serving the SPA from the API — nothing
   * below changes.
   */
  if (WS_URL) {
    const proto = WS_URL.startsWith('https') || WS_URL.startsWith('wss')
      ? 'wss' : 'ws';
    return `${proto}://${WS_URL.replace(/^(https?|wss?):\/\//, '')}${path}`;
  }
  if (BASE_URL) {
    const proto = BASE_URL.startsWith('https') ? 'wss' : 'ws';
    return `${proto}://${BASE_URL.replace(/^https?:\/\//, '')}${path}`;
  }
  const proto = window.location.protocol === 'https:' ? 'wss' : 'ws';
  return `${proto}://${window.location.host}${path}`;
}
