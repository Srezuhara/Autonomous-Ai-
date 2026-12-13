import { useCallback, useEffect, useRef, useState } from 'react';
import { motion } from 'framer-motion';
import {
  ShieldCheck, Users, Boxes, Activity, RotateCcw, AlertTriangle, Flag,
} from 'lucide-react';
import { api } from '../api/client';
import type {
  AdminBuild, AdminUser, IntegrityReport, HealthStatus, GalleryReport,
} from '../api/client';
import { useAuth } from '../auth/useAuth';
import { appItem, appStagger, CHIP_ID, layoutSpring } from '../lib/motion';
import './Admin.css';

/**
 * Admin — builds, users and pipeline integrity (Phase 30).
 *
 * Three rules this page exists to hold to, all of them about NOT overstating
 * what the platform knows:
 *
 *  1. **Only an executing check renders as a pass.** A verified `sql_schema`
 *     means the source reads correctly and nothing was ever run. The server
 *     sends `executing_checks` so this page does not have to keep its own list
 *     and drift from it.
 *  2. **"No record" and "unreadable" are not passes, and are not each other.**
 *     They get their own cells, because a build whose record cannot be parsed
 *     is a different problem from one that predates records — and on
 *     2026-09-17 exactly one build acquired the second kind.
 *  3. **Key STATE, never key material.** `ready` / `revoked` / `missing`, and
 *     `revoked` is a user who must re-enter a key, not one who never had one.
 */

const TABS = [
  { id: 'builds',    label: 'Builds',    icon: Boxes },
  { id: 'users',     label: 'Users',     icon: Users },
  { id: 'integrity', label: 'Integrity', icon: ShieldCheck },
  { id: 'gallery',   label: 'Gallery',   icon: Flag },
] as const;

type TabId = typeof TABS[number]['id'];

/** Builds refresh while you watch; 5s matches the dashboard's poll. */
const POLL_MS = 5000;

const STATUSES = ['', 'done', 'done_with_context', 'unusable', 'failed', 'running', 'queued'];

/** The shared badge vocabulary (globals.css), not a private one for this page. */
function statusBadge(status: string): string {
  if (status === 'done') return 'badge badge-success';
  if (status === 'failed' || status === 'cancelled' || status === 'unusable') return 'badge badge-error';
  if (status === 'done_with_context') return 'badge badge-warning';
  if (status === 'running' || status === 'queued') return 'badge badge-accent';
  return 'badge';
}

/**
 * `revoked` is amber and `missing` is neutral, deliberately. A revoked key is an
 * action someone must take; a missing one is a user who has not started. Giving
 * them one colour would merge two different situations into one.
 */
function keyBadge(state: AdminUser['key_state']): string {
  if (state === 'ready') return 'badge badge-success';
  if (state === 'revoked') return 'badge badge-warning';
  return 'badge';
}


/**
 * Fetch on mount, re-fetch when `key` changes, optionally poll.
 *
 * `key` rather than a caller-supplied dependency ARRAY: a variable dep list
 * cannot be checked by the hooks lint, so it silently stops catching a stale
 * closure for every caller. The fetcher lives in a ref so an inline arrow — a
 * new function every render — does not itself count as a change.
 */
function useAsync<T>(fn: () => Promise<T>, key: string, poll = 0) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // Assigned in an effect, not during render: a ref written while rendering is
  // a mutation React is allowed to discard or replay.
  const fnRef = useRef(fn);
  useEffect(() => { fnRef.current = fn; });

  const run = useCallback(async () => {
    try {
      setData(await fnRef.current());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void run();
    if (!poll) return;
    const t = setInterval(() => { void run(); }, poll);
    return () => clearInterval(t);
  }, [run, poll, key]);

  return { data, error, loading, refetch: run };
}


function BuildsTab() {
  const [status, setStatus] = useState('');
  const [page, setPage] = useState(0);
  const limit = 25;

  const { data, error, loading } = useAsync<{
    total: number; builds: AdminBuild[];
  }>(() => api.adminBuilds(limit, page * limit, status || undefined),
    `${status}:${page}`, POLL_MS);

  if (loading && !data) return <p className="admin__muted">Loading builds…</p>;
  if (error) return <p className="admin__error">{error}</p>;
  if (!data) return null;

  const pages = Math.ceil(data.total / limit);

  return (
    <>
      <div className="admin__filters">
        {STATUSES.map((s) => (
          <button
            key={s || 'all'}
            type="button"
            className="chip"
            aria-pressed={status === s}
            onClick={() => { setStatus(s); setPage(0); }}
          >
            {status === s && (
              <motion.span layoutId={CHIP_ID} className="chip__active"
                           transition={layoutSpring} aria-hidden />
            )}
            <span className="chip__label">{s || 'All'}</span>
          </button>
        ))}
        {/* `total` is every match, not the page length — so this is the real
            count even when the page shows 25 of them. */}
        <span className="admin__count">{data.total} build{data.total === 1 ? '' : 's'}</span>
      </div>

      <div className="admin__tablewrap" role="region" aria-label="Table, scrolls sideways" tabIndex={0}>
        <table className="admin__table">
          <thead>
            <tr>
              <th>Build</th><th>Owner</th><th>Status</th><th>Shape</th>
              <th>Runtime</th><th>Tokens</th>
            </tr>
          </thead>
          <tbody>
            {data.builds.map((b) => (
              <tr key={b.build_id}>
                <td>
                  <span className="admin__name">{b.app_name || 'unnamed'}</span>
                  <span className="admin__id">{b.build_id.slice(0, 8)}</span>
                </td>
                {/* A build with no owner predates accounts. Saying so beats an
                    empty cell that reads like a missing email. */}
                <td>{b.owner_email ?? <span className="admin__muted">no account</span>}</td>
                <td><span className={statusBadge(b.status)}>{b.status}</span></td>
                <td>{b.build_shape || <span className="admin__muted">—</span>}</td>
                <td>{b.smoke_summary || <span className="admin__muted">—</span>}</td>
                <td className="figure">{b.total_tokens?.toLocaleString() ?? '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {pages > 1 && (
        <div className="admin__pager">
          <button type="button" className="chip" disabled={page === 0}
                  onClick={() => setPage((p) => p - 1)}>Previous</button>
          <span className="admin__muted">Page {page + 1} of {pages}</span>
          <button type="button" className="chip" disabled={page + 1 >= pages}
                  onClick={() => setPage((p) => p + 1)}>Next</button>
        </div>
      )}
    </>
  );
}


function UsersTab() {
  const { user: me } = useAuth();
  const { data, error, loading, refetch } =
    useAsync<{ users: AdminUser[] }>(() => api.adminUsers(), 'users');
  const [busy, setBusy] = useState<string | null>(null);

  const toggle = async (u: AdminUser) => {
    setBusy(u.id);
    try {
      await api.adminSetUserDisabled(u.id, !u.disabled);
      await refetch();
    } finally {
      setBusy(null);
    }
  };

  if (loading && !data) return <p className="admin__muted">Loading users…</p>;
  if (error) return <p className="admin__error">{error}</p>;
  if (!data) return null;

  return (
    <div className="admin__tablewrap" role="region" aria-label="Table, scrolls sideways" tabIndex={0}>
      <table className="admin__table">
        <thead>
          <tr>
            <th>User</th><th>Role</th><th>Builds</th><th>Key</th><th>Last build</th><th />
          </tr>
        </thead>
        <tbody>
          {data.users.map((u) => (
            <tr key={u.id} className={u.disabled ? 'admin__row--off' : undefined}>
              <td>
                <span className="admin__name">{u.email}</span>
                {!!u.disabled && <span className="badge badge-error">disabled</span>}
              </td>
              <td>{u.role}</td>
              <td className="figure">{u.build_count}</td>
              <td>
                {/* Three states, never two. `revoked` is a saved key that has
                    stopped verifying — that user must re-enter one, which is a
                    different message from "has never supplied a key". */}
                {/* An admin never holds a personal key (the server refuses one)
                    and builds on the operator pool; "missing" read like a
                    problem to fix. */}
                {u.role === 'admin'
                  ? <span className="badge" title="Admins build on the operator's key pool">operator pool</span>
                  : <span className={keyBadge(u.key_state)}>{u.key_state}</span>}
                {u.role !== 'admin' && u.key_last4 && <span className="admin__id">··{u.key_last4}</span>}
              </td>
              <td>{u.last_build_at?.slice(0, 10) ?? <span className="admin__muted">never</span>}</td>
              <td>
                {/* The server refuses this too (400). Disabling it here means
                    the admin is not invited to try. */}
                <button
                  type="button"
                  className="chip"
                  disabled={busy === u.id || u.id === me?.id}
                  title={u.id === me?.id
                    ? 'You cannot disable the account you are signed in to'
                    : undefined}
                  onClick={() => void toggle(u)}
                >
                  {u.disabled ? 'Enable' : 'Disable'}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


/**
 * Reports against published projects (Phase 32). Unpublishing resolves every
 * open report on that project; the entry leaves the gallery immediately.
 */
function GalleryTab() {
  const { data, error, loading, refetch } =
    useAsync<{ reports: GalleryReport[] }>(() => api.adminGalleryReports(), 'gallery');
  const [busy, setBusy] = useState<string | null>(null);

  const unpublish = async (lineageId: string) => {
    setBusy(lineageId);
    try {
      await api.adminUnpublish(lineageId);
      await refetch();
    } finally {
      setBusy(null);
    }
  };

  if (loading && !data) return <p className="admin__muted">Loading reports…</p>;
  if (error) return <p className="admin__error">{error}</p>;
  if (!data) return null;
  if (data.reports.length === 0) {
    return <p className="admin__muted">No open reports.</p>;
  }

  return (
    <div className="admin__tablewrap" role="region" aria-label="Table, scrolls sideways" tabIndex={0}>
      <table className="admin__table">
        <thead>
          <tr><th>Project</th><th>Reason</th><th>Reported by</th><th>When</th><th /></tr>
        </thead>
        <tbody>
          {data.reports.map((r) => (
            <tr key={r.id}>
              <td>
                <span className="admin__name">{r.title || 'Untitled'}</span>
                {r.visibility !== 'public' && <span className="badge badge-neutral">not public</span>}
              </td>
              <td>{r.reason}</td>
              <td>{r.reporter_email ?? <span className="admin__muted">deleted user</span>}</td>
              <td>{r.created_at.slice(0, 10)}</td>
              <td>
                <button
                  type="button"
                  className="chip"
                  disabled={busy === r.lineage_id}
                  onClick={() => void unpublish(r.lineage_id)}
                >
                  {r.visibility === 'public' ? 'Unpublish' : 'Resolve'}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


function IntegrityTab() {
  const { data, error, loading } =
    useAsync<IntegrityReport>(() => api.adminIntegrity(), 'integrity');
  const health = useAsync<HealthStatus>(() => api.getAdminHealth(), 'health');
  const [resetting, setResetting] = useState(false);

  const resetKeys = async () => {
    setResetting(true);
    try {
      await api.resetKeys();
      await health.refetch();
    } finally {
      setResetting(false);
    }
  };

  if (loading && !data) return <p className="admin__muted">Loading integrity…</p>;
  if (error) return <p className="admin__error">{error}</p>;
  if (!data) return null;

  const executing = new Set(data.executing_checks);
  const r = data.records;
  const exhausted = health.data?.llm?.groq_keys_exhausted ?? 0;

  return (
    <>
      <div className="admin__cards">
        <div className="admin__card">
          <span className="ulabel">Builds</span>
          <strong className="figure">{r.total}</strong>
        </div>
        <div className="admin__card">
          <span className="ulabel">With a record</span>
          <strong className="figure">{r.with_record}</strong>
        </div>
        {/* Not a pass. These builds predate the verification record and nothing
            ever looked at them. */}
        <div className="admin__card admin__card--muted">
          <span className="ulabel">No record</span>
          <strong className="figure">{r.no_record}</strong>
        </div>
        {/* Not a pass either, and not the same thing. A record that does not
            parse is a DESTROYED record — treating it as "no findings" is how a
            broken build scores clean. */}
        <div className={`admin__card ${r.unreadable ? 'admin__card--bad' : ''}`}>
          <span className="ulabel">Unreadable</span>
          <strong className="figure">{r.unreadable}</strong>
          {r.unreadable > 0 && (
            <span className="admin__warn">
              <AlertTriangle size={11} /> a stored record cannot be parsed
            </span>
          )}
        </div>
      </div>

      <h3 className="admin__h3">By check</h3>
      <p className="admin__muted admin__note">
        Only a check that <em>runs</em> the artifact is shown as proof it works.
        A verified static check means the source reads correctly and nothing was
        executed.
      </p>
      <div className="admin__tablewrap" role="region" aria-label="Table, scrolls sideways" tabIndex={0}>
        <table className="admin__table">
          <thead>
            <tr>
              <th>Check</th><th>Verified</th><th>Failed</th>
              <th>Not run</th><th>N/A</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(data.per_check).map(([check, counts]) => (
              <tr key={check}>
                <td>
                  <span className="admin__name">{check}</span>
                  {executing.has(check)
                    ? <span className="badge badge-accent" title="Runs the artifact">executes</span>
                    : <span className="badge" title="Reads the source only">static</span>}
                </td>
                <td className={`figure ${executing.has(check) ? 'admin__pass' : ''}`}>
                  {counts.verified ?? 0}
                </td>
                <td className="figure">{counts.failed ?? 0}</td>
                <td className="figure">{counts.not_run ?? 0}</td>
                {/* `not_applicable` sits in its own column and is never added
                    to verified: a check that did not apply says nothing. */}
                <td className="figure admin__muted">{counts.not_applicable ?? 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h3 className="admin__h3">Operator keys</h3>
      {health.data ? (
        <div className="admin__keys">
          <span>
            {health.data.llm.groq_keys_available ?? 0} of{' '}
            {health.data.llm.groq_keys_total ?? 0} holding quota
          </span>
          {/* This control used to sit in the status pill for every signed-in
              user, behind a condition that public `/health` made permanently
              false. It belongs here, where the data to decide it exists. */}
          <button type="button" className="chip" disabled={resetting || !exhausted}
                  onClick={() => void resetKeys()}>
            <RotateCcw size={12} className={resetting ? 'spin-icon' : ''} />
            Reset {exhausted} exhausted
          </button>
        </div>
      ) : (
        <p className="admin__muted">Key detail unavailable.</p>
      )}
    </>
  );
}


export default function Admin() {
  const [tab, setTab] = useState<TabId>('builds');

  return (
    <motion.div className="page-wrapper admin" variants={appStagger()}
                initial="hidden" animate="visible">
      <motion.header className="page-head" variants={appItem}>
        <h1 className="page-head__title">
          <Activity size={20} strokeWidth={2} /> Admin
        </h1>
        <p className="page-head__sub">
          Every build on the platform, who owns it, and whether the pipeline
          actually verified it.
        </p>
      </motion.header>

      <motion.div className="admin__tabs" role="tablist" variants={appItem}>
        {TABS.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={tab === id}
            className="chip"
            onClick={() => setTab(id)}
          >
            <Icon size={13} />
            <span className="chip__label">{label}</span>
          </button>
        ))}
      </motion.div>

      <motion.section variants={appItem} role="tabpanel">
        {tab === 'builds'    && <BuildsTab />}
        {tab === 'users'     && <UsersTab />}
        {tab === 'integrity' && <IntegrityTab />}
        {tab === 'gallery'   && <GalleryTab />}
      </motion.section>
    </motion.div>
  );
}
