import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { Alert, AuthLayout, Field, PasswordField } from './AuthLayout';
import { describeAuthError, passwordProblem } from './messages';

export default function ResetPassword() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [email, setEmail] = useState(params.get('email') ?? '');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const pwProblem = password ? passwordProblem(password) : null;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    const problem = passwordProblem(password);
    if (problem) { setError(problem); return; }
    setError(null);
    setBusy(true);
    try {
      await api.resetPassword(email.trim(), code, password);
      // Every existing session was signed out by the reset; sign in afresh.
      navigate(`/login?reset=1&email=${encodeURIComponent(email.trim())}`, { replace: true });
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout
      eyebrow="Reset password"
      title={<>Choose a new <em>password</em></>}
      sub={<>If an account exists for {email ? <strong>{email}</strong> : 'that address'}, we've sent it a 6-digit code.</>}
    >
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        {!params.get('email') && (
          <Field
            label="Email" type="email" name="email" autoComplete="email" required
            value={email} onChange={e => setEmail(e.target.value)}
          />
        )}
        <Field
          label="Reset code" name="code" className="field__input--code"
          inputMode="numeric" autoComplete="one-time-code" maxLength={6} required
          value={code} onChange={e => setCode(e.target.value.replace(/\D/g, '').slice(0, 6))}
        />
        <PasswordField
          label="New password" name="new-password" autoComplete="new-password" required
          value={password} onChange={e => setPassword(e.target.value)}
          hint={pwProblem ?? 'At least 8 characters. Signing in again is required everywhere.'}
          invalid={!!pwProblem}
        />
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit" disabled={busy || code.length !== 6 || !password || !email}
               icon={<ArrowRight size={14} />}>
            {busy ? 'Saving…' : 'Set new password'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        <Link className="auth-link" to={`/forgot-password?email=${encodeURIComponent(email)}`}>
          Send a new code
        </Link>
        <Link className="auth-link" to="/login">Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
