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
    const save = vi.spyOn(api, 'addGroqKey').mockResolvedValue({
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
    vi.spyOn(api, 'addGroqKey').mockRejectedValue(new ApiError(422, 'groq_key_invalid'));
    renderAt(NO_KEY, '/setup-key', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_wrong_key_000000000000');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Groq rejected this key');
    expect(screen.queryByTestId('where')).toBeNull();
  });

  it('a valid key that is out of quota today is saved, and the user is told before moving on', async () => {
    vi.spyOn(api, 'addGroqKey').mockResolvedValue({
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

  it('walks a first-timer through getting a key: Groq opens in a new tab', () => {
    renderAt(NO_KEY, '/setup-key?next=%2Fdashboard', setupRoute);
    const open = screen.getByRole('link', { name: /open console\.groq\.com\/keys/i });
    expect(open).toHaveAttribute('href', 'https://console.groq.com/keys');
    expect(open).toHaveAttribute('target', '_blank');
    expect(open.getAttribute('rel')).toContain('noreferrer');
    expect(screen.getByText('Create a key and copy it')).toBeInTheDocument();
    expect(screen.getByText('Paste it here')).toBeInTheDocument();
  });

  it('takes several keys and saves them in the order they were typed', async () => {
    const add = vi.spyOn(api, 'addGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now',
      uses_operator_pool: false, warning: null,
    });
    renderAt(NO_KEY, '/setup-key?next=%2Fbuild', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_first_key_00000000AAAA');
    await userEvent.click(screen.getByRole('button', { name: /add another key/i }));
    await userEvent.type(screen.getByLabelText('Groq API key 2'), 'gsk_second_key_0000000BBBB');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/build'));
    expect(add.mock.calls.map(c => c[0])).toEqual(['gsk_first_key_00000000AAAA', 'gsk_second_key_0000000BBBB']);
  });

  it('when one of several keys is refused, it stays to say which, and keeps the others saved', async () => {
    vi.spyOn(api, 'addGroqKey')
      .mockResolvedValueOnce({ required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now',
                               uses_operator_pool: false, warning: null })
      .mockRejectedValueOnce(new ApiError(422, 'groq_key_invalid'));
    renderAt(NO_KEY, '/setup-key?next=%2Fbuild', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_first_key_00000000AAAA');
    await userEvent.click(screen.getByRole('button', { name: /add another key/i }));
    await userEvent.type(screen.getByLabelText('Groq API key 2'), 'gsk_wrong_key_00000000BBBB');
    await userEvent.click(screen.getByRole('button', { name: /check and continue/i }));
    expect(await screen.findByText(/Saved: …AAAA/)).toBeInTheDocument();
    expect(screen.getByText(/Groq rejected this key/)).toBeInTheDocument();
    expect(screen.queryByTestId('where')).toBeNull();
    // The refused key is left in the first field, ready to fix; and the way on is offered.
    expect(screen.getByLabelText('Groq API key')).toHaveValue('gsk_wrong_key_00000000BBBB');
    await userEvent.click(screen.getByRole('button', { name: /continue without it/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/build'));
  });

  it('?add=1 lets someone who already has a key add another', async () => {
    const add = vi.spyOn(api, 'addGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now',
      uses_operator_pool: false, warning: null,
    });
    renderAt(WITH_KEY, '/setup-key?add=1&next=%2Faccount', setupRoute);
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_backup_key_0000000CCCC');
    await userEvent.click(screen.getByRole('button', { name: /^check and add$/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/account'));
    expect(add).toHaveBeenCalledWith('gsk_backup_key_0000000CCCC');
  });

  it('replace mode takes one key and PUTs it, with no "add another"', async () => {
    const save = vi.spyOn(api, 'saveGroqKey').mockResolvedValue({
      required: true, present: true, ready: true, last4: 'DDDD', verified_at: 'now',
      uses_operator_pool: false, warning: null,
    });
    renderAt(WITH_KEY, '/setup-key?replace=1&next=%2Fbuild', setupRoute);
    expect(screen.queryByRole('button', { name: /add another key/i })).toBeNull();
    await userEvent.type(screen.getByLabelText('Groq API key'), 'gsk_new_key_000000000DDDD');
    await userEvent.click(screen.getByRole('button', { name: /check and replace/i }));
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/build'));
    expect(save).toHaveBeenCalledWith('gsk_new_key_000000000DDDD');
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

describe('api.addGroqKey', () => {
  it('POSTs the key to /keys once, then refreshes the signed-in user', async () => {
    setSession({ access_token: 'tok', token_type: 'bearer', expires_in: 900, user: NO_KEY });
    fetchMock
      .mockResolvedValueOnce(json(200, { required: true, present: true, ready: true, last4: 'AAAA' }))
      .mockResolvedValueOnce(json(200, WITH_KEY));
    await api.addGroqKey('gsk_test_key_0000000000AAAA');
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain('/auth/me/groq-key/keys');
    expect(init.method).toBe('POST');
    expect(JSON.parse(String(init.body))).toEqual({ key: 'gsk_test_key_0000000000AAAA' });
    expect(getCurrentUser()?.groq_key?.ready).toBe(true);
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

describe('Account → Groq keys', () => {
  const usage = { estimate: true as const, limit_per_model: 200000,
                  models: { 'openai/gpt-oss-120b': { tokens_used: 12000, tokens_remaining: 188000 } } };
  const TWO_KEYS = {
    required: true, present: true, ready: true, last4: 'AAAA', verified_at: 'now', uses_operator_pool: false,
    count: 2, working: 2, max_keys: 5,
    keys: [
      { key_id: 'fp_a', last4: 'AAAA', verified_at: 'now', created_at: 'now', primary: true, usage },
      { key_id: 'fp_b', last4: 'BBBB', verified_at: 'now', created_at: 'now', primary: false, usage },
    ],
  };

  it('lists the keys in the order builds use them, by their last four only', async () => {
    vi.spyOn(api, 'getGroqKey').mockResolvedValue(TWO_KEYS);
    renderAt(WITH_KEY, '/account', <Route path="/account" element={<Account />} />);
    const list = await screen.findByRole('list', { name: /saved groq keys/i });
    const rows = list.querySelectorAll('li');
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent('…AAAA');
    expect(rows[0]).toHaveTextContent('Used first');
    expect(rows[1]).toHaveTextContent('…BBBB');
    expect(rows[1]).toHaveTextContent('Backup');
    expect(rows[0]).toHaveTextContent('≈12K of 200K tokens used today');
    expect(screen.getByRole('link', { name: /add another key/i }))
      .toHaveAttribute('href', '/setup-key?add=1&next=%2Faccount');
  });

  it('can move a backup key to the front, and remove a key after confirming', async () => {
    vi.spyOn(api, 'getGroqKey').mockResolvedValue(TWO_KEYS);
    const first = vi.spyOn(api, 'makeGroqKeyPrimary').mockResolvedValue(TWO_KEYS);
    const remove = vi.spyOn(api, 'removeGroqKey').mockResolvedValue(undefined);
    renderAt(WITH_KEY, '/account', <Route path="/account" element={<Account />} />);
    await userEvent.click(await screen.findByRole('button', { name: 'Use key …BBBB first' }));
    expect(first).toHaveBeenCalledWith('fp_b');
    await userEvent.click(screen.getByRole('button', { name: 'Remove key …AAAA' }));
    expect(screen.getByText('Remove the key ending …AAAA?')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /^remove key$/i }));
    expect(remove).toHaveBeenCalledWith('fp_a');
  });

  it('warns before removing the only working key', async () => {
    vi.spyOn(api, 'getGroqKey').mockResolvedValue({
      ...TWO_KEYS, count: 1, working: 1, keys: [TWO_KEYS.keys[0]],
    });
    renderAt(WITH_KEY, '/account', <Route path="/account" element={<Account />} />);
    await userEvent.click(await screen.findByRole('button', { name: 'Remove key …AAAA' }));
    expect(screen.getByText(/only working key/)).toBeInTheDocument();
  });

  it('marks a key Groq refused, and offers no "use first" for it', async () => {
    vi.spyOn(api, 'getGroqKey').mockResolvedValue({
      ...TWO_KEYS, working: 1,
      keys: [{ ...TWO_KEYS.keys[0], verified_at: null, primary: false }, { ...TWO_KEYS.keys[1], primary: true }],
    });
    renderAt(WITH_KEY, '/account', <Route path="/account" element={<Account />} />);
    expect(await screen.findByText(/Not working: Groq refused it/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Use key …AAAA first' })).toBeNull();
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
