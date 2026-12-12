import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import Admin from './Admin';
import { RequireAdmin } from '../auth/RequireAdmin';
import NotFound from './NotFound';
import { renderPage, TEST_USER } from '../test/harness';
import { api } from '../api/client';
import type { AdminUser, IntegrityReport } from '../api/client';

/**
 * Admin console (Phase 30).
 *
 * These tests are mostly about what the page must NOT say. The console is the
 * place someone goes to ask "is the pipeline actually verifying anything", and
 * the three ways to answer that wrongly are to count a static check as proof
 * the app runs, to count a build with no record as a pass, and to count a
 * record that cannot be parsed as one with no findings.
 */

const ADMIN = { ...TEST_USER, role: 'admin' };
const asAdmin = { status: 'authenticated' as const, user: ADMIN, isAdmin: true };
const asUser = { status: 'authenticated' as const, user: TEST_USER, isAdmin: false };

function build(over: Record<string, unknown> = {}) {
  return {
    build_id: 'aaaaaaaa-1111-2222-3333-444444444444',
    app_name: 'TaskFlow', app_type: 'web_app', status: 'done',
    created_at: '2026-09-17T10:00:00Z', completed_at: null,
    duration_seconds: 120, total_tokens: 83056, progress_percent: 100,
    completion_reason: null, build_shape: 'web_api', smoke_summary: '8/8 routes',
    owner_id: 'u1', owner_email: 'owner@example.com', ...over,
  };
}

function user(over: Partial<AdminUser> = {}): AdminUser {
  return {
    id: 'u1', email: 'owner@example.com', role: 'user', display_name: null,
    email_verified_at: '2026-09-01T00:00:00Z', disabled: 0, token_version: 0,
    created_at: '2026-09-01T00:00:00Z', build_count: 3,
    last_build_at: '2026-09-17T10:00:00Z', key_state: 'ready',
    key_last4: 'c3kN', key_verified_at: '2026-09-01T00:00:00Z', ...over,
  };
}

function integrity(over: Partial<IntegrityReport> = {}): IntegrityReport {
  return {
    records: { total: 103, with_record: 31, no_record: 71, unreadable: 1 },
    per_check: {
      runtime_smoke: { verified: 6, failed: 14, not_run: 0, not_applicable: 10 },
      sql_schema:    { verified: 20, failed: 2, not_run: 0, not_applicable: 9 },
    },
    per_shape: { web_api: { builds: 11, verified: 43, failed: 24 } },
    executing_checks: ['runtime_smoke', 'cli_smoke', 'static_smoke',
                       'package_smoke', 'generated_tests'],
    record_buckets: ['no_record', 'unreadable'],
    ...over,
  };
}

beforeEach(() => {
  vi.spyOn(api, 'adminBuilds').mockResolvedValue(
    { total: 1, limit: 25, offset: 0, builds: [build()] } as never);
  vi.spyOn(api, 'adminUsers').mockResolvedValue({ users: [user()] } as never);
  vi.spyOn(api, 'adminIntegrity').mockResolvedValue(integrity() as never);
  vi.spyOn(api, 'getAdminHealth').mockResolvedValue({
    status: 'healthy', version: '1', timestamp: '',
    llm: { status: 'healthy', groq_keys_total: 8, groq_keys_available: 6,
           groq_keys_exhausted: 2 },
  } as never);
});

describe('RequireAdmin', () => {
  // 404 and not a redirect: a redirect to /login says "there is something here,
  // sign in for it". The server answers 404 for the same reason.
  it('shows a non-admin exactly what an unknown URL shows', () => {
    const { container } = renderPage(
      <RequireAdmin><Admin /></RequireAdmin>, { auth: asUser });
    const notFound = renderPage(<NotFound />, { auth: asUser });

    expect(screen.getAllByText('Not found').length).toBeGreaterThan(0);
    expect(container.textContent).toContain(notFound.container.textContent);
  });

  it('never renders the console for a non-admin', () => {
    renderPage(<RequireAdmin><Admin /></RequireAdmin>, { auth: asUser });
    expect(screen.queryByRole('tab', { name: /builds/i })).not.toBeInTheDocument();
  });

  it('does not flash "not found" while the session is still loading', () => {
    const { container } = renderPage(
      <RequireAdmin><Admin /></RequireAdmin>,
      { auth: { status: 'loading', user: null, isAdmin: false } });
    expect(screen.queryByText('Not found')).not.toBeInTheDocument();
    expect(container.querySelector('[aria-busy]')).toBeInTheDocument();
  });

  it('renders the console for an admin', async () => {
    renderPage(<RequireAdmin><Admin /></RequireAdmin>, { auth: asAdmin });
    expect(await screen.findByRole('tab', { name: /builds/i })).toBeInTheDocument();
  });
});

describe('Admin — builds', () => {
  it('lists builds with their owner', async () => {
    renderPage(<Admin />, { auth: asAdmin });
    expect(await screen.findByText('TaskFlow')).toBeInTheDocument();
    expect(screen.getByText('owner@example.com')).toBeInTheDocument();
  });

  // A build predating accounts has no owner. An empty cell reads like a bug.
  it('says so when a build has no owner rather than showing a blank', async () => {
    vi.mocked(api.adminBuilds).mockResolvedValue(
      { total: 1, limit: 25, offset: 0, builds: [build({ owner_email: null })] } as never);
    renderPage(<Admin />, { auth: asAdmin });
    expect(await screen.findByText('no account')).toBeInTheDocument();
  });

  // `total` is every match, not the page length — the count must come from it.
  it('shows the total number of matches, not the page size', async () => {
    vi.mocked(api.adminBuilds).mockResolvedValue(
      { total: 103, limit: 25, offset: 0, builds: [build()] } as never);
    renderPage(<Admin />, { auth: asAdmin });
    expect(await screen.findByText('103 builds')).toBeInTheDocument();
  });

  it('asks the server for the chosen status instead of filtering locally', async () => {
    renderPage(<Admin />, { auth: asAdmin });
    await screen.findByText('TaskFlow');
    await userEvent.click(screen.getByRole('button', { name: 'failed' }));
    await waitFor(() => {
      expect(api.adminBuilds).toHaveBeenCalledWith(25, 0, 'failed');
    });
  });
});

describe('Admin — users', () => {
  it('shows key state and never key material', async () => {
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /users/i }));
    expect(await screen.findByText('ready')).toBeInTheDocument();
    // The last four characters are not a secret; anything longer would be.
    expect(screen.getByText('··c3kN')).toBeInTheDocument();
  });

  // Three states, never two: `revoked` is a user who must re-enter a key.
  it('distinguishes a revoked key from a missing one', async () => {
    vi.mocked(api.adminUsers).mockResolvedValue({ users: [
      user({ id: 'u1', email: 'a@x.com', key_state: 'revoked' }),
      user({ id: 'u2', email: 'b@x.com', key_state: 'missing', key_last4: null }),
    ] } as never);
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /users/i }));
    expect(await screen.findByText('revoked')).toBeInTheDocument();
    expect(screen.getByText('missing')).toBeInTheDocument();
  });

  // An admin has no personal key by design; "missing" read like a fault.
  it('shows an admin as on the operator pool, and a keyless user still as missing', async () => {
    vi.mocked(api.adminUsers).mockResolvedValue({ users: [
      user({ id: 'u0', email: 'boss@x.com', role: 'admin', key_state: 'missing', key_last4: null }),
      user({ id: 'u2', email: 'b@x.com', key_state: 'missing', key_last4: null }),
    ] } as never);
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /users/i }));
    const adminRow = (await screen.findByText('boss@x.com')).closest('tr')!;
    expect(adminRow).toHaveTextContent('operator pool');
    expect(adminRow).not.toHaveTextContent('missing');
    const userRow = screen.getByText('b@x.com').closest('tr')!;
    expect(userRow).toHaveTextContent('missing');
    expect(userRow).not.toHaveTextContent('operator pool');
  });

  it('disables a user through the API', async () => {
    const spy = vi.spyOn(api, 'adminSetUserDisabled')
      .mockResolvedValue({ user: user({ disabled: 1 }) } as never);
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /users/i }));
    await userEvent.click(await screen.findByRole('button', { name: 'Disable' }));
    expect(spy).toHaveBeenCalledWith('u1', true);
  });

  // The server refuses this with 400. Disabling the control means the admin is
  // not invited to try in the first place.
  it('will not offer to disable the account you are signed in to', async () => {
    vi.mocked(api.adminUsers).mockResolvedValue(
      { users: [user({ id: ADMIN.id, email: ADMIN.email, role: 'admin' })] } as never);
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /users/i }));
    expect(await screen.findByRole('button', { name: 'Disable' })).toBeDisabled();
  });
});

describe('Admin — integrity', () => {
  async function openIntegrity() {
    renderPage(<Admin />, { auth: asAdmin });
    await userEvent.click(await screen.findByRole('tab', { name: /integrity/i }));
  }

  it('counts builds with no record separately, and not as passes', async () => {
    await openIntegrity();
    const card = (await screen.findByText('No record')).closest('.admin__card')!;
    expect(within(card as HTMLElement).getByText('71')).toBeInTheDocument();
  });

  // THE 2026-09-17 DEFECT, on screen. A record that cannot be parsed is not a
  // record with no findings.
  it('shows unreadable records as a problem in their own right', async () => {
    await openIntegrity();
    const card = (await screen.findByText('Unreadable')).closest('.admin__card')!;
    expect(within(card as HTMLElement).getByText('1')).toBeInTheDocument();
    expect(card).toHaveClass('admin__card--bad');
    expect(screen.getByText(/cannot be parsed/i)).toBeInTheDocument();
  });

  it('does not colour the unreadable card when there are none', async () => {
    vi.mocked(api.adminIntegrity).mockResolvedValue(integrity({
      records: { total: 10, with_record: 10, no_record: 0, unreadable: 0 },
    }) as never);
    await openIntegrity();
    const card = (await screen.findByText('Unreadable')).closest('.admin__card')!;
    expect(card).not.toHaveClass('admin__card--bad');
  });

  // A verified static check means the source reads correctly and NOTHING ran.
  it('marks only checks that execute the artifact as such', async () => {
    await openIntegrity();
    const runtime = (await screen.findByText('runtime_smoke')).closest('tr')!;
    const sql = screen.getByText('sql_schema').closest('tr')!;
    expect(within(runtime).getByText('executes')).toBeInTheDocument();
    expect(within(sql).getByText('static')).toBeInTheDocument();
  });

  it('shows a static check\'s verified count without the pass colour', async () => {
    await openIntegrity();
    const runtime = (await screen.findByText('runtime_smoke')).closest('tr')!;
    const sql = screen.getByText('sql_schema').closest('tr')!;
    expect(within(runtime).getByText('6')).toHaveClass('admin__pass');
    expect(within(sql).getByText('20')).not.toHaveClass('admin__pass');
  });

  // The list comes from the server so the page cannot drift from
  // `tools/verification.EXECUTING_CHECKS`.
  it('takes the executing list from the response, not a local copy', async () => {
    vi.mocked(api.adminIntegrity).mockResolvedValue(integrity({
      executing_checks: [],
    }) as never);
    await openIntegrity();
    const runtime = (await screen.findByText('runtime_smoke')).closest('tr')!;
    expect(within(runtime).getByText('static')).toBeInTheDocument();
  });
});
