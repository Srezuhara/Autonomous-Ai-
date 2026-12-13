import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { ExternalLink, KeyRound, LogOut } from 'lucide-react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError } from '../api/client';
import type { SavedGroqKey } from '../api/client';
import { GROQ_KEYS_URL } from './auth/messages';
import { useAuth } from '../auth/useAuth';
import { Alert, PasswordField } from './auth/AuthLayout';
import { describeAuthError, describeKeyError } from './auth/messages';
import './auth/auth.css';
import { parseServerTime } from '../lib/time';

const ADD_KEY_HREF = `/setup-key?add=1&next=${encodeURIComponent('/account')}`;

function usedToday(k: SavedGroqKey): string | null {
  const models = Object.values(k.usage?.models ?? {});
  if (!models.length || !k.usage) return null;
  const used = Math.max(...models.map(m => m.tokens_used));
  const limit = k.usage.limit_per_model;
  return `≈${Math.round(used / 1000)}K of ${Math.round(limit / 1000)}K tokens used today`;
}

/**
 * Phase 29: the account's own Groq keys, in the order builds try them. Only
 * each key's last four characters are ever shown; a key itself never comes
 * back from the server.
 */
function GroqKeySection() {
  const { user } = useAuth();
  const gate = user?.groq_key;
  const queryClient = useQueryClient();
  const [confirming, setConfirming] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const { data } = useQuery({
    queryKey: ['groq-keys', gate?.ready, gate?.last4],
    queryFn: api.getGroqKey,
    enabled: !!gate?.required,
  });

  if (!gate?.required) {
    return (
      <section className="panel panel--pad" aria-labelledby="account-key">
        <h2 id="account-key" className="ulabel account-section__label">Groq keys</h2>
        <p className="auth-sub">As an administrator, your builds use the platform’s own key pool.</p>
      </section>
    );
  }

  const keys = data?.keys ?? [];
  const working = keys.filter(k => k.verified_at).length;
  const max = data?.max_keys ?? 5;

  async function run(action: () => Promise<unknown>) {
    setError(null);
    setBusy(true);
    try {
      await action();
      setConfirming(null);
      await queryClient.invalidateQueries({ queryKey: ['groq-keys'] });
    } catch (err) {
      setError(describeKeyError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel panel--pad" aria-labelledby="account-key">
      <h2 id="account-key" className="ulabel account-section__label">Groq keys</h2>
      {gate.ready ? (
        <p className="auth-sub">
          <KeyRound size={13} aria-hidden /> Your builds run on your key ending <strong>…{gate.last4}</strong>
          {keys.length > 1 && <>, and switch to the next key below if Groq refuses it or it runs out of today’s quota</>}.
        </p>
      ) : (
        <p className="auth-sub">
          {gate.last4
            ? <>Groq no longer accepts your key ending <strong>…{gate.last4}</strong>. Add a working one to build again.</>
            : 'No key saved. You need one to start a build.'}
        </p>
      )}

      {keys.length > 0 && (
        <ol className="account-keys" aria-label="Saved Groq keys, in the order builds use them">
          {keys.map((k, i) => {
            const usage = usedToday(k);
            const lastWorking = !!k.verified_at && working === 1;
            return (
              <li className="account-key" key={k.key_id}>
                <span className="account-key__n">{i + 1}</span>
                <div className="account-key__main">
                  <span className="account-key__id">…{k.last4}</span>
                  <span className={`account-key__state${k.verified_at ? '' : ' account-key__state--bad'}`}>
                    {!k.verified_at ? 'Not working: Groq refused it'
                      : k.primary ? 'Used first' : 'Backup'}
                    {k.verified_at && usage ? ` · ${usage}` : ''}
                  </span>
                </div>
                <div className="account-key__actions">
                  {k.verified_at && !k.primary && (
                    <button type="button" className="btn btn-ghost" disabled={busy}
                            onClick={() => run(() => api.makeGroqKeyPrimary(k.key_id))}
                            aria-label={`Use key …${k.last4} first`}>
                      Use first
                    </button>
                  )}
                  {confirming !== k.key_id && (
                    <button type="button" className="btn btn-ghost" disabled={busy}
                            onClick={() => setConfirming(k.key_id)} aria-label={`Remove key …${k.last4}`}>
                      Remove
                    </button>
                  )}
                </div>
                {confirming === k.key_id && (
                  <div className="account-key__confirm">
                    <p className="auth-sub">
                      {lastWorking
                        ? 'This is your only working key. Without it you cannot build until you add one again.'
                        : `Remove the key ending …${k.last4}?`}
                    </p>
                    <button type="button" className="btn-danger" disabled={busy}
                            onClick={() => run(() => api.removeGroqKey(k.key_id))}>
                      Remove key
                    </button>
                    <button type="button" className="btn btn-ghost" onClick={() => setConfirming(null)}>Keep it</button>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      )}

      <div className="account-actions">
        {keys.length < max && (
          <Link className="btn btn-secondary" to={ADD_KEY_HREF}>
            {keys.length ? 'Add another key' : 'Add a key'}
          </Link>
        )}
        <a className="auth-link" href={GROQ_KEYS_URL} target="_blank" rel="noreferrer">
          Manage keys at Groq <ExternalLink size={11} aria-hidden />
        </a>
      </div>
      <p className="field__hint">
        Keys from the same Groq account share one quota, so a second key adds capacity only if it
        comes from a different Groq account; otherwise it is a spare. Up to {max} keys.
      </p>
      {error && <Alert kind="error">{error}</Alert>}
    </section>
  );
}

export default function Account() {
  const { user, signOut } = useAuth();
  const navigate = useNavigate();
  const [confirming, setConfirming] = useState(false);
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (!user) return null;   // RequireAuth guarantees a user; this satisfies the type

  async function onSignOut() {
    await signOut();
    navigate('/login', { replace: true });
  }

  async function onDelete(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await api.deleteAccount(password);
      // A hard navigation, not navigate(): deleteAccount clears the session,
      // which makes this page's RequireAuth redirect to /login?next=/account
      // first — and the in-app navigate lost that race, so the "account
      // deleted" notice never showed (found by the browser walkthrough).
      // The account is gone server-side; a fresh page load is the honest end.
      window.location.replace('/login?deleted=1');
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
      setBusy(false);
    }
  }

  return (
    <div className="page-wrapper">
      <header className="page-head">
        <div className="page-head__text">
          <span className="page-head__kicker">Account</span>
          <h1 className="page-head__title">Your account</h1>
          <p className="page-head__sub">Signed in as {user.email}.</p>
        </div>
      </header>

      <div className="account-grid">
        <section className="panel panel--pad" aria-labelledby="account-details">
          <h2 id="account-details" className="ulabel account-section__label">Details</h2>
          <dl className="account-rows">
            <div className="account-row"><dt>Email</dt><dd>{user.email}</dd></div>
            <div className="account-row"><dt>Name</dt><dd>{user.display_name || '—'}</dd></div>
            <div className="account-row"><dt>Role</dt><dd>{user.role === 'admin' ? 'Administrator' : 'Member'}</dd></div>
            {user.created_at && (
              <div className="account-row">
                <dt>Member since</dt>
                <dd>{parseServerTime(user.created_at).toLocaleDateString()}</dd>
              </div>
            )}
          </dl>
        </section>

        <section className="panel panel--pad" aria-labelledby="account-session">
          <h2 id="account-session" className="ulabel account-section__label">Session</h2>
          <p className="auth-sub">Signing out ends your session on every device.</p>
          <button type="button" className="btn btn-secondary" onClick={onSignOut}>
            <LogOut size={14} aria-hidden /> Sign out everywhere
          </button>
        </section>

        <GroqKeySection />

        <section className="panel panel--pad account-danger" aria-labelledby="account-delete">
          <h2 id="account-delete" className="account-danger__title">Delete account</h2>
          <p className="auth-sub">
            Permanently deletes your account, every build you have made, and their files.
            This cannot be undone.
          </p>
          {!confirming ? (
            <button type="button" className="btn-danger" onClick={() => setConfirming(true)}>
              Delete my account…
            </button>
          ) : (
            <form className="auth-form" onSubmit={onDelete}>
              <PasswordField
                label="Confirm with your password" name="password" autoComplete="current-password"
                required value={password} onChange={e => setPassword(e.target.value)}
                invalid={!!error}
              />
              {error && <Alert kind="error">{error}</Alert>}
              <button type="submit" className="btn-danger" disabled={busy || !password}>
                {busy ? 'Deleting…' : 'Delete account and all builds'}
              </button>
            </form>
          )}
        </section>
      </div>
    </div>
  );
}
