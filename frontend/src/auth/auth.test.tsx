import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { api, ApiError } from '../api/client';
import { getAccessToken, refreshSession, setSession } from '../api/session';
import { tabId } from '../api/tab';
import { safeNext } from './next';
import { RequireAuth } from './RequireAuth';
import { StaticAuthProvider } from './AuthContext';
import Login from '../pages/auth/Login';
import VerifyEmail from '../pages/auth/VerifyEmail';

const USER = {
  id: 'u1', email: 'a@example.com', display_name: null, role: 'user', email_verified: true,
};

function json(status: number, body: unknown) {
  return { ok: status >= 200 && status < 300, status, statusText: String(status), json: async () => body };
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  setSession(null);
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

// ── The session layer ──────────────────────────────────────────────────────────

describe('fetchAPI and the session', () => {
  it('sends the access token as a Bearer header', async () => {
    setSession({ access_token: 'tok-1', token_type: 'bearer', expires_in: 900, user: USER });
    fetchMock.mockResolvedValue(json(200, { projects: [], total: 0, limit: 50, offset: 0 }));
    await api.listProjects();
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer tok-1');
  });

  it('on a 401, refreshes ONCE and retries ONCE with the new token', async () => {
    setSession({ access_token: 'stale', token_type: 'bearer', expires_in: 900, user: USER });
    fetchMock
      .mockResolvedValueOnce(json(401, { detail: 'not_authenticated' }))            // the call
      .mockResolvedValueOnce(json(200, { access_token: 'fresh', token_type: 'bearer', expires_in: 900, user: USER })) // refresh
      .mockResolvedValueOnce(json(200, { projects: [], total: 0, limit: 50, offset: 0 })); // retry
    await api.listProjects();
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[1][0]).toContain('/auth/refresh');
    const refreshInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect((refreshInit.headers as Record<string, string>)['X-Requested-With']).toBe('fetch');
    const retryInit = fetchMock.mock.calls[2][1] as RequestInit;
    expect((retryInit.headers as Record<string, string>).Authorization).toBe('Bearer fresh');
    expect(getAccessToken()).toBe('fresh');
  });

  it('names this tab on refresh and on sign-in, with one id that survives a reload', async () => {
    sessionStorage.clear();
    fetchMock
      .mockResolvedValueOnce(json(200, { access_token: 't', token_type: 'bearer', expires_in: 900, user: USER }))
      .mockResolvedValueOnce(json(200, { access_token: 't', token_type: 'bearer', expires_in: 900, user: USER }));
    await api.login('a@example.com', 'pw');
    await refreshSession();
    const loginTab = (fetchMock.mock.calls[0][1].headers as Record<string, string>)['X-Tab-Id'];
    const refreshTab = (fetchMock.mock.calls[1][1].headers as Record<string, string>)['X-Tab-Id'];
    expect(loginTab).toMatch(/^[0-9a-f]{32}$/);
    expect(refreshTab).toBe(loginTab);
    // The id lives in sessionStorage, which a reload keeps and a new tab lacks.
    expect(sessionStorage.getItem('srezix.tab')).toBe(loginTab);
    sessionStorage.clear();                        // a new tab
    expect(tabId()).not.toBe(loginTab);
  });

  it('a failed refresh ends the session and surfaces the 401', async () => {
    setSession({ access_token: 'stale', token_type: 'bearer', expires_in: 900, user: USER });
    fetchMock
      .mockResolvedValueOnce(json(401, { detail: 'not_authenticated' }))
      .mockResolvedValueOnce(json(401, { detail: 'not_authenticated' }));
    await expect(api.listProjects()).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(2);     // no retry loop
    expect(getAccessToken()).toBeNull();
  });

  it('six simultaneous 401s make ONE refresh call (single-flight)', async () => {
    setSession({ access_token: 'stale', token_type: 'bearer', expires_in: 900, user: USER });
    let refreshes = 0;
    fetchMock.mockImplementation(async (url: string, init: RequestInit) => {
      if (url.includes('/auth/refresh')) {
        refreshes += 1;
        await new Promise(r => setTimeout(r, 10));
        return json(200, { access_token: 'fresh', token_type: 'bearer', expires_in: 900, user: USER });
      }
      const auth = (init.headers as Record<string, string>).Authorization;
      return auth === 'Bearer fresh' ? json(200, { ok: true }) : json(401, { detail: 'not_authenticated' });
    });
    await Promise.all(Array.from({ length: 6 }, () => api.getStats()));
    expect(refreshes).toBe(1);
  });

  it('errors carry the server code for screens to act on', async () => {
    fetchMock.mockResolvedValueOnce(json(403, { detail: 'email_not_verified' }));
    const err = await api.login('a@example.com', 'x').catch(e => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err.code).toBe('email_not_verified');
    expect(err.status).toBe(403);
  });

  it('logout clears the session even if the server call fails', async () => {
    setSession({ access_token: 'tok', token_type: 'bearer', expires_in: 900, user: USER });
    fetchMock.mockRejectedValueOnce(new Error('network down'));
    await api.logout().catch(() => {});
    expect(getAccessToken()).toBeNull();
  });

  it('the download asks for a short-lived link, then navigates to it', async () => {
    setSession({ access_token: 'tok', token_type: 'bearer', expires_in: 900, user: USER });
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    fetchMock.mockResolvedValueOnce(json(200, { url: '/projects/b1/download?token=abc', expires_in: 60 }));
    await api.downloadZip('b1');
    expect(fetchMock.mock.calls[0][0]).toContain('/projects/b1/download-link');
    expect(assign).toHaveBeenCalledWith('/projects/b1/download?token=abc');
  });
});

// ── Open redirect ──────────────────────────────────────────────────────────────

describe('safeNext', () => {
  it.each([
    ['/projects/abc', '/projects/abc'],
    ['/build?x=1', '/build?x=1'],
  ])('keeps an in-site path %s', (raw, want) => expect(safeNext(raw)).toBe(want));

  it.each([
    'https://evil.example/phish', '//evil.example', '/\\evil.example', 'javascript:alert(1)', '', null,
  ])('refuses %s and falls back to the dashboard', raw => {
    expect(safeNext(raw as string | null)).toBe('/dashboard');
  });
});

// ── Guards ─────────────────────────────────────────────────────────────────────

function Where() {
  const loc = useLocation();
  return <div data-testid="where">{loc.pathname + loc.search}</div>;
}

function withAuth(value: Parameters<typeof StaticAuthProvider>[0]['value'], route: string, ui: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <StaticAuthProvider value={value}>
        <MemoryRouter initialEntries={[route]}>
          <Routes>
            <Route path="/secret" element={<RequireAuth><div>secret page</div></RequireAuth>} />
            <Route path="*" element={<Where />} />
          </Routes>
          {ui}
        </MemoryRouter>
      </StaticAuthProvider>
    </QueryClientProvider>,
  );
}

describe('RequireAuth', () => {
  it('sends an anonymous visitor to /login, remembering where they were going', () => {
    withAuth({ status: 'anonymous' }, '/secret?tab=2', null);
    expect(screen.getByTestId('where').textContent).toBe('/login?next=%2Fsecret%3Ftab%3D2');
  });

  it('never redirects while the session is still being checked', () => {
    withAuth({ status: 'loading' }, '/secret', null);
    expect(screen.queryByTestId('where')).toBeNull();
    expect(screen.queryByText('secret page')).toBeNull();
  });

  it('shows the page to a signed-in, verified user', () => {
    withAuth({ status: 'authenticated', user: USER }, '/secret', null);
    expect(screen.getByText('secret page')).toBeInTheDocument();
  });

  it('sends an unverified user to /verify', () => {
    withAuth({ status: 'authenticated', user: { ...USER, email_verified: false } }, '/secret', null);
    expect(screen.getByTestId('where').textContent).toBe('/verify?email=a%40example.com');
  });
});

// ── Screens ────────────────────────────────────────────────────────────────────

function renderScreen(path: string, element: ReactNode, route = path) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <StaticAuthProvider value={{ status: 'anonymous' }}>
        <MemoryRouter initialEntries={[route]}>
          <Routes>
            <Route path={path} element={element} />
            <Route path="*" element={<Where />} />
          </Routes>
        </MemoryRouter>
      </StaticAuthProvider>
    </QueryClientProvider>,
  );
}

describe('Login', () => {
  it('signs in and goes where ?next= said', async () => {
    const login = vi.spyOn(api, 'login').mockResolvedValue({
      access_token: 't', token_type: 'bearer', expires_in: 900, user: USER,
    });
    renderScreen('/login', <Login />, '/login?next=%2Fprojects%2Fb1');
    await userEvent.type(screen.getByLabelText('Email'), 'a@example.com');
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse');
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/projects/b1'));
    expect(login).toHaveBeenCalledWith('a@example.com', 'correct horse');
  });

  it('an unverified account goes to the code screen, not an error', async () => {
    vi.spyOn(api, 'login').mockRejectedValue(new ApiError(403, 'email_not_verified'));
    renderScreen('/login', <Login />);
    await userEvent.type(screen.getByLabelText('Email'), 'a@example.com');
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse');
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent)
      .toBe('/verify?email=a%40example.com&sent=1'));
  });

  it('wrong credentials say so without saying which part was wrong', async () => {
    vi.spyOn(api, 'login').mockRejectedValue(new ApiError(401, 'invalid_credentials'));
    renderScreen('/login', <Login />);
    await userEvent.type(screen.getByLabelText('Email'), 'a@example.com');
    await userEvent.type(screen.getByLabelText('Password'), 'nope nope');
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('do not match an account');
  });

  it('an open-redirect ?next= is ignored', async () => {
    vi.spyOn(api, 'login').mockResolvedValue({
      access_token: 't', token_type: 'bearer', expires_in: 900, user: USER,
    });
    renderScreen('/login', <Login />, '/login?next=https%3A%2F%2Fevil.example');
    await userEvent.type(screen.getByLabelText('Email'), 'a@example.com');
    await userEvent.type(screen.getByLabelText('Password'), 'correct horse');
    await userEvent.click(screen.getByRole('button', { name: /sign in/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/dashboard'));
  });
});

describe('VerifyEmail', () => {
  it('accepts digits only, six of them, and verifies', async () => {
    const verify = vi.spyOn(api, 'verifyEmail').mockResolvedValue({
      access_token: 't', token_type: 'bearer', expires_in: 900, user: USER,
    });
    renderScreen('/verify', <VerifyEmail />, '/verify?email=a%40example.com&sent=1');
    const input = screen.getByLabelText('Verification code');
    await userEvent.type(input, '12ab34-56789');
    expect(input).toHaveValue('123456');
    await userEvent.click(screen.getByRole('button', { name: /verify/i }));
    await waitFor(() => expect(verify).toHaveBeenCalledWith('a@example.com', '123456'));
  });

  it('the resend button waits out the server’s one-per-minute limit', () => {
    renderScreen('/verify', <VerifyEmail />, '/verify?email=a%40example.com&sent=1');
    expect(screen.getByRole('button', { name: /send a new code in/i })).toBeDisabled();
  });
});
