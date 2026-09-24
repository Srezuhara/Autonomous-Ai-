import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, Navigate, useNavigate } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { useAuth } from '../../auth/useAuth';
import { Alert, AuthLayout, Field, PasswordField } from './AuthLayout';
import { describeAuthError, passwordProblem } from './messages';
import { TurnstileWidget, turnstileReady, useTurnstile }
  from '../../components/shared/Turnstile';

export default function Register() {
  const navigate = useNavigate();
  const { status } = useAuth();
  const [name, setName] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const turnstile = useTurnstile();

  if (status === 'authenticated') return <Navigate to="/dashboard" replace />;

  const pwProblem = password ? passwordProblem(password) : null;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    const problem = passwordProblem(password);
    if (problem) { setError(problem); return; }
    setError(null);
    setBusy(true);
    try {
      await api.register(email.trim(), password, name.trim() || undefined,
                         turnstile.token || undefined);
      // The same answer whether or not the address was already registered —
      // so the next screen says "check your email", never "account created".
      navigate(`/verify?email=${encodeURIComponent(email.trim())}&sent=1`, { replace: true });
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout
      eyebrow="Create account"
      title={<>Start <em>building</em></>}
      sub="Describe an app, get working code — with a report of exactly what was checked."
    >
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <Field
          label="Name (optional)" name="name" autoComplete="name" maxLength={80}
          value={name} onChange={e => setName(e.target.value)}
        />
        <Field
          label="Email" type="email" name="email" autoComplete="email" required
          value={email} onChange={e => setEmail(e.target.value)}
          hint="We'll send a 6-digit code here to confirm it's yours."
        />
        <PasswordField
          label="Password" name="new-password" autoComplete="new-password" required
          value={password} onChange={e => setPassword(e.target.value)}
          hint={pwProblem ?? 'At least 8 characters.'} invalid={!!pwProblem}
        />
        <TurnstileWidget state={turnstile} />
        <p className="auth-legal">
          By creating an account you agree to the{' '}
          <Link className="auth-link" to="/terms">Terms</Link> and the{' '}
          <Link className="auth-link" to="/aup">Acceptable Use Policy</Link>.
          The <Link className="auth-link" to="/privacy">Privacy Notice</Link> says
          what we keep and why.
        </p>
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit"
               disabled={busy || !email || !password || !turnstileReady(turnstile)}
               icon={<ArrowRight size={14} />}>
            {busy ? 'Creating account…' : 'Create account'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        <span>Already have an account? <Link className="auth-link" to="/login">Sign in</Link></span>
      </div>
    </AuthLayout>
  );
}
