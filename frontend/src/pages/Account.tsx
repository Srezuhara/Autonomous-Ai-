import { useState } from 'react';
import type { FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import { LogOut } from 'lucide-react';
import { api, ApiError } from '../api/client';
import { useAuth } from '../auth/useAuth';
import { Alert, PasswordField } from './auth/AuthLayout';
import { describeAuthError } from './auth/messages';
import './auth/auth.css';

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
                <dd>{new Date(user.created_at + (user.created_at.endsWith('Z') ? '' : 'Z')).toLocaleDateString()}</dd>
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
