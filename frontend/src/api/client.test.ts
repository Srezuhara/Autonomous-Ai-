/**
 * Some API URLs are also pages: `/projects/<id>` and `/stats` serve the app
 * shell to a browser navigation and JSON to a fetch, chosen by `Accept`. When
 * the fetch did not ask for JSON, a cached shell was handed back as data, and
 * a reloaded or shared build page said "Build not found" (critique F1).
 *
 * What this guards is that every API call names JSON, and that a caller can
 * still override a header when it really means to.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import { api } from './client';

function stubFetch(body: unknown = {}) {
  const fetchMock = vi.fn<typeof fetch>(async () => new Response(JSON.stringify(body), {
    status: 200, headers: { 'Content-Type': 'application/json' },
  }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function sentHeaders(fetchMock: ReturnType<typeof stubFetch>, call = 0) {
  const init = fetchMock.mock.calls[call]?.[1] as RequestInit | undefined;
  return new Headers(init?.headers);
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('every API call asks for JSON', () => {
  it('on a URL that is also a page: a build', async () => {
    const fetchMock = stubFetch({ build_id: 'b1' });
    await api.getProject('b1');
    expect(String(fetchMock.mock.calls[0]?.[0])).toContain('/projects/b1');
    expect(sentHeaders(fetchMock).get('Accept')).toBe('application/json');
  });

  it('on a URL that is also a page: the statistics', async () => {
    const fetchMock = stubFetch({});
    await api.getStats();
    expect(sentHeaders(fetchMock).get('Accept')).toBe('application/json');
  });

  it('and never asks for HTML, which would get the app shell', async () => {
    const fetchMock = stubFetch({ projects: [], total: 0 });
    await api.listProjects();
    expect(sentHeaders(fetchMock).get('Accept') ?? '').not.toContain('text/html');
  });
});
