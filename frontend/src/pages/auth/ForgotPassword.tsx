import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { Alert, AuthLayout, Field } from './AuthLayout';
import { describeAuthError } from './messages';
import { TurnstileWidget, turnstileReady, useTurnstile }
  from '../../components/shared/Turnstile';

export default function ForgotPassword() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const [email, setEmail] = useState(params.get('email') ?? '');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const turnstile = useTurnstile();

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await api.forgotPassword(email.trim(), turnstile.token || undefined);
      // Same next step whether or not the address has an account.
      navigate(`/reset-password?email=${encodeURIComponent(email.trim())}`, { replace: true });
    } catch (err) {
      setError(describeAuthError(err instanceof ApiError ? err.code : undefined));
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout
      eyebrow="Reset password"
      title={<>Forgot your <em>password?</em></>}
      sub="Enter your email and we'll send you a code to set a new one."
    >
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <Field
          label="Email" type="email" name="email" autoComplete="email" required
          value={email} onChange={e => setEmail(e.target.value)}
        />
        <TurnstileWidget state={turnstile} />
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit" disabled={busy || !email || !turnstileReady(turnstile)} icon={<ArrowRight size={14} />}>
            {busy ? 'Sending…' : 'Send reset code'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        <Link className="auth-link" to="/login">Back to sign in</Link>
      </div>
    </AuthLayout>
  );
}
