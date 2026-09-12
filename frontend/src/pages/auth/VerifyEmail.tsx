import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { useAuth } from '../../auth/useAuth';
import { Alert, AuthLayout, Field } from './AuthLayout';
import { describeAuthError } from './messages';

/** The server sends at most one code a minute; the button waits the same. */
const RESEND_COOLDOWN_MS = 60_000;

export default function VerifyEmail() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { status } = useAuth();
  const [email, setEmail] = useState(params.get('email') ?? '');
  const [code, setCode] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(
    params.get('sent') === '1'
      ? 'If that address can receive email, a 6-digit code is on its way. It expires in 10 minutes.'
      : null,
  );
  const [busy, setBusy] = useState(false);
  const [resendAt, setResendAt] = useState(() => (params.get('sent') === '1' ? Date.now() + RESEND_COOLDOWN_MS : 0));
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    if (resendAt <= Date.now()) return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [resendAt]);

  if (status === 'authenticated') return <Navigate to="/dashboard" replace />;

  const wait = Math.max(0, Math.ceil((resendAt - now) / 1000));

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await api.verifyEmail(email.trim(), code);
      navigate('/dashboard', { replace: true });
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  async function resend() {
    setError(null);
    try {
      await api.resendCode(email.trim());
      setNote('A new code is on its way. Only the newest code works.');
      setResendAt(Date.now() + RESEND_COOLDOWN_MS);
      setNow(Date.now());
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
    }
  }

  return (
    <AuthLayout
      eyebrow="Verify email"
      title={<>Check your <em>inbox</em></>}
      sub={email
        ? <>Enter the 6-digit code we sent to <strong>{email}</strong>.</>
        : 'Enter your email and the 6-digit code we sent you.'}
    >
      {note && <Alert kind="info">{note}</Alert>}
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        {!params.get('email') && (
          <Field
            label="Email" type="email" name="email" autoComplete="email" required
            value={email} onChange={e => setEmail(e.target.value)}
          />
        )}
        <Field
          label="Verification code" name="code" className="field__input--code"
          inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" maxLength={6}
          required value={code} invalid={!!error}
          onChange={e => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
        />
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit" disabled={busy || code.length !== 6 || !email} icon={<ArrowRight size={14} />}>
            {busy ? 'Verifying…' : 'Verify and continue'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        <button type="button" className="auth-link" onClick={resend} disabled={wait > 0 || !email}>
          {wait > 0 ? `Send a new code in ${wait}s` : 'Send a new code'}
        </button>
        <Link className="auth-link" to="/login">Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
