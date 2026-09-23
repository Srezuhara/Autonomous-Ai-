/**
 * The WebSocket URL, and the one deployment that needs its own variable.
 *
 * On Vercel the API is reached through rewrites, which make every HTTP call
 * same-origin. A rewrite cannot carry a WebSocket upgrade, so with a relative
 * BASE_URL the socket would take its host from the page — the Vercel domain —
 * and dial a host that does not serve it. `VITE_WS_URL` is what points it at
 * the API's own origin, and these pin that it wins, that it is optional, and
 * that nothing changes when it is unset.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';

afterEach(() => {
  vi.resetModules();
  vi.unstubAllEnvs();
});

async function load() {
  return await import('./base');
}

describe('wsUrl', () => {
  it('takes the host from the page when nothing is configured', async () => {
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe(
      `${window.location.protocol === 'https:' ? 'wss' : 'ws'}://${window.location.host}/ws/jobs/abc`,
    );
  });

  it('uses VITE_WS_URL when it is set, which is the Vercel case', async () => {
    vi.stubEnv('VITE_WS_URL', 'https://api.example.com');
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe('wss://api.example.com/ws/jobs/abc');
  });

  it('accepts a wss:// spelling of the same thing', async () => {
    vi.stubEnv('VITE_WS_URL', 'wss://api.example.com');
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe('wss://api.example.com/ws/jobs/abc');
  });

  it('stays ws:// for a plain-http API host', async () => {
    vi.stubEnv('VITE_WS_URL', 'http://127.0.0.1:8000');
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe('ws://127.0.0.1:8000/ws/jobs/abc');
  });

  it('wins over VITE_API_URL, because only the socket needs the direct host', async () => {
    vi.stubEnv('VITE_API_URL', 'https://spa.example.com');
    vi.stubEnv('VITE_WS_URL', 'https://api.example.com');
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe('wss://api.example.com/ws/jobs/abc');
  });

  it('falls back to VITE_API_URL when only that is set', async () => {
    vi.stubEnv('VITE_API_URL', 'https://api.example.com');
    const { wsUrl } = await load();
    expect(wsUrl('/ws/jobs/abc')).toBe('wss://api.example.com/ws/jobs/abc');
  });

  it('leaves BASE_URL relative by default, so HTTP calls stay same-origin', async () => {
    const { BASE_URL } = await load();
    expect(BASE_URL).toBe('');
  });
});
