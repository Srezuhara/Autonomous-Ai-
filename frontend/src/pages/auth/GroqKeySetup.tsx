import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight, ExternalLink } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { useAuth } from '../../auth/useAuth';
import { safeNext } from '../../auth/next';
import { Alert, AuthLayout, PasswordField } from './AuthLayout';
import { describeKeyError } from './messages';

/**
 * Phase 29: the Groq key gate — the step after verifying an email address.
 *
 * Every account builds on its own Groq key, so nobody spends anyone else's
 * quota. The server checks the key with small calls (a free model list, then
 * one tiny answer from each model) before saving it, encrypted; after that it
 * only ever shows the last four characters.
 *
 * `?replace=1` shows the form to someone who already has a working key (the
 * Replace button in Account); otherwise they are sent on to `next`.
 */
export default function GroqKeySetup() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { status, user, signOut } = useAuth();
  const next = safeNext(params.get('next'));
  const replacing = params.get('replace') === '1';
  const [key, setKey] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [outOfQuota, setOutOfQuota] = useState(false);
  const [busy, setBusy] = useState(false);

  if (status === 'loading') return <div className="route-fallback" aria-busy />;
  if (status === 'anonymous' || !user) {
    return <Navigate to={`/login?next=${encodeURIComponent('/setup-key')}`} replace />;
  }
  const gate = user.groq_key;
  if (!gate?.required) return <Navigate to={next} replace />;              // an admin: the pool
  // Not while a save is in flight: saving flips `ready` BEFORE the reply's
  // out-of-quota warning is read, and redirecting then would swallow it.
  if (gate.ready && !replacing && !outOfQuota && !busy) return <Navigate to={next} replace />;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      const saved = await api.saveGroqKey(key.trim());
      setKey('');
      if (saved.warning === 'groq_key_out_of_quota') {
        // Valid, and saved — but spent for today. Say so before moving on,
        // or their first build stops at once and looks like our fault.
        setOutOfQuota(true);
      } else {
        navigate(next, { replace: true });
      }
    } catch (err) {
      setError(describeKeyError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  if (outOfQuota) {
    return (
      <AuthLayout eyebrow="Groq key" title={<>Key <em>saved</em></>}>
        <Alert kind="info">
          Groq says this key is out of quota for today. It refills continuously, at
          about 8,333 tokens an hour per model; a build needs roughly 80–120K.
        </Alert>
        <div className="auth-submit">
          <CTA type="button" onClick={() => navigate(next, { replace: true })} icon={<ArrowRight size={14} />}>
            Continue
          </CTA>
        </div>
      </AuthLayout>
    );
  }

  return (
    <AuthLayout
      eyebrow="Groq key"
      title={replacing ? <>Replace your <em>key</em></> : <>Add your <em>Groq key</em></>}
      sub={<>
        Builds run on your own Groq account, so your quota is yours alone. A free
        key works: create one at{' '}
        <a className="auth-link" href="https://console.groq.com/keys" target="_blank" rel="noreferrer">
          console.groq.com/keys <ExternalLink size={11} aria-hidden />
        </a>.
      </>}
    >
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <PasswordField
          label="Groq API key" name="groq-key" autoComplete="off" spellCheck={false}
          placeholder="gsk_…" required value={key} invalid={!!error}
          hint="We check it with Groq using a few tokens, then store it encrypted. You will only ever see its last four characters."
          onChange={e => setKey(e.target.value)}
        />
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit" disabled={busy || !key.trim()} icon={<ArrowRight size={14} />}>
            {busy ? 'Checking with Groq…' : replacing ? 'Check and replace' : 'Check and continue'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        {replacing
          ? <Link className="auth-link" to={next}>Keep the current key</Link>
          : <Link className="auth-link" to="/account">Account</Link>}
        <button type="button" className="auth-link" onClick={async () => {
          await signOut();
          navigate('/login', { replace: true });
        }}>
          Sign out
        </button>
      </div>
    </AuthLayout>
  );
}
