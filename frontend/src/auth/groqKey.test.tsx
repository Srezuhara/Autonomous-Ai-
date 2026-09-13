import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { api, ApiError } from '../api/client';
import { getCurrentUser, setSession } from '../api/session';
import type { AuthUser } from '../api/session';
import { RequireAuth } from './RequireAuth';
import { StaticAuthProvider } from './AuthContext';
import GroqKeySetup from '../pages/auth/GroqKeySetup';
import Account from '../pages/Account';
import NewBuild from '../pages/NewBuild';

/**
 * Phase 29 — the Groq key gate in the browser: every account builds on its
 * own key, and without a working one the app sends them to add it.
 */

const NO_KEY: AuthUser = {
  id: 'u1', email: 'a@example.com', display_name: null, role: 'user', email_verified: true,
  groq_key: { required: true, ready: false, last4: null },
};
const WITH_KEY: AuthUser = { ...NO_KEY, groq_key: { required: true, ready: true, last4: 'AAAA' } };
const REVOKED: AuthUser = { ...NO_KEY, groq_key: { required: true, ready: false, last4: 'AAAA' } };
const ADMIN: AuthUser = { ...NO_KEY, role: 'admin', groq_key: { required: false, ready: true, last4: null } };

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

function Where() {
  const loc = useLocation();
  return <div data-testid="where">{loc.pathname + loc.search}</div>;
}

function renderAt(user: AuthUser | null, route: string, routes: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <StaticAuthProvider value={user ? { status: 'authenticated', user } : { status: 'anonymous' }}>
        <MemoryRouter initialEntries={[route]}>
          <Routes>
            {routes}
            <Route path="*" element={<Where />} />
          </Routes>
        </MemoryRouter>
      </StaticAuthProvider>
    </QueryClientProvider>,
  );
}

const guarded = (
  <>
    <Route path="/secret" element={<RequireAuth><div>secret page</div></RequireAuth>} />
    <Route path="/account" element={<RequireAuth><div>account page</div></RequireAuth>} />
  </>
);

describe('RequireAuth and the key gate', () => {
  it('sends an account with no working key to /setup-key, remembering where it was going', () => {
    renderAt(NO_KEY, '/secret?tab=2', guarded);
    expect(screen.getByTestId('where').textContent).toBe('/setup-key?next=%2Fsecret%3Ftab%3D2');
  });

  it('a key Groq has since refused counts as no key', () => {
    renderAt(REVOKED, '/secret', guarded);
    expect(screen.getByTestId('where').textContent).toBe('/setup-key?next=%2Fsecret');
  });

  it('leaves Account reachable, so a keyless user can still sign out or delete', () => {
    renderAt(NO_KEY, '/account', guarded);
    expect(screen.getByText('account page')).toBeInTheDocument();
  });

  it('lets a user with a working key in', () => {
    renderAt(WITH_KEY, '/secret', guarded);
    expect(screen.getByText('secret page')).toBeInTheDocument();
  });

  it('never gates an admin, whose builds use the operator pool', () => {
    renderAt(ADMIN, '/secret', guarded);
    expect(screen.getByText('secret page')).toBeInTheDocument();
  });
});

const setupRoute = <Route path="/setup-key" element={<GroqKeySetup />} />;

describe('GroqKeySetup', () => {
  it('takes the key in a hidden field, saves it, and goes where ?next= said', async () => {
    const save = vi.spyOn(api, 'saveGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now',
      uses_operator_pool: false, warning: null,
    });
    renderAt(NO_KEY, '/setup-key?next=%2Fbuild', setupRoute);
    const input = screen.getByLabelText('Groq API key');
    expect(input).toHaveAttribute('type', 'password');
    await userEvent.type(input, '  gsk_test_key_0000000000AAAA  ');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/build'));
    expect(save).toHaveBeenCalledWith('gsk_test_key_0000000000AAAA');
  });

  it('says why a key was refused, in words', async () => {
    vi.spyOn(api, 'saveGroqKey').mockRejectedValue(new ApiError(422, 'groq_key_invalid'));
    renderAt(NO_KEY, '/setup-key', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_wrong_key_000000000000');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Groq rejected this key');
    expect(screen.queryByTestId('where')).toBeNull();
  });

  it('a valid key that is out of quota today is saved, and the user is told before moving on', async () => {
    vi.spyOn(api, 'saveGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now',
      uses_operator_pool: false, warning: 'groq_key_out_of_quota',
    });
    renderAt(NO_KEY, '/setup-key?next=%2Fbuild', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_spent_key_00000000000');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    expect(await screen.findByText(/out of quota for today/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /continue/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/build'));
  });

  it('a user who already has a working key is sent straight on', () => {
    renderAt(WITH_KEY, '/setup-key?next=%2Fstats', setupRoute);
    expect(screen.getByTestId('where').textContent).toBe('/stats');
  });

  it('…unless they came to replace it', () => {
    renderAt(WITH_KEY, '/setup-key?replace=1&next=%2Faccount', setupRoute);
    expect(screen.getByRole('button', { name: /check and replace/i })).toBeInTheDocument();
  });

  it('an admin never sees it', () => {
    renderAt(ADMIN, '/setup-key', setupRoute);
    expect(screen.getByTestId('where').textContent).toBe('/dashboard');
  });

  it('an open-redirect ?next= is ignored', () => {
    renderAt(WITH_KEY, '/setup-key?next=https%3A%2F%2Fevil.example', setupRoute);
    expect(screen.getByTestId('where').textContent).toBe('/dashboard');
  });

  it('a signed-out visitor is sent to sign in first', () => {
    renderAt(null, '/setup-key', setupRoute);
    expect(screen.getByTestId('where').textContent).toBe('/login?next=%2Fsetup-key');
  });
});

describe('api.saveGroqKey', () => {
  it('PUTs the key once, then refreshes the signed-in user so the gate opens', async () => {
    setSession({ access_token: 'tok', token_type: 'bearer', expires_in: 900, user: NO_KEY });
    fetchMock
      .mockResolvedValueOnce(json(200, { required: true, present: true, ready: true, last4: 'AAAA' }))
      .mockResolvedValueOnce(json(200, WITH_KEY));
    await api.saveGroqKey('gsk_test_key_0000000000AAAA');
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/auth/me/groq-key');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(String(init.body))).toEqual({ key: 'gsk_test_key_0000000000AAAA' });
    expect(fetchMock.mock.calls[1][0]).toContain('/auth/me');
    expect(getCurrentUser()?.groq_key?.ready).toBe(true);
  });
});

describe('Account → Groq key', () => {
  it('shows only the last four characters, and can remove the key', async () => {
    const remove = vi.spyOn(api, 'deleteGroqKey').mockResolvedValue(undefined);
    renderAt(WITH_KEY, '/account', <Route path="/account" element={<Account />} />);
    expect(screen.getByText('…AAAA')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /replace key/i }))
      .toHaveAttribute('href', '/setup-key?replace=1&next=%2Faccount');
    await userEvent.click(screen.getByRole('button', { name: /^remove$/i }));
    await userEvent.click(screen.getByRole('button', { name: /remove key/i }));
    expect(remove).toHaveBeenCalledOnce();
  });

  it('tells an admin their builds use the pool', () => {
    renderAt(ADMIN, '/account', <Route path="/account" element={<Account />} />);
    expect(screen.getByText(/platform’s own key pool/)).toBeInTheDocument();
  });
});

describe('NewBuild and a key revoked since it was saved', () => {
  it('a 403 groq_key_* on submit goes back to the gate, and returns to New build after', async () => {
    vi.spyOn(api, 'getGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now', uses_operator_pool: false,
    });
    vi.spyOn(api, 'createProject').mockRejectedValue(new ApiError(403, 'groq_key_invalid'));
    renderAt(WITH_KEY, '/build', <Route path="/build" element={<NewBuild />} />);
    await userEvent.type(screen.getByLabelText(/your app/i), 'A small todo API with SQLite storage please');
    await userEvent.click(screen.getByRole('button', { name: /build app/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent)
      .toBe('/setup-key?replace=1&next=%2Fbuild'));
  });
});
