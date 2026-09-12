import { useState } from 'react';
import type { FormEvent } from 'react';
import { Link, Navigate, useNavigate, useSearchParams } from 'react-router-dom';
import { ArrowRight } from 'lucide-react';
import { api, ApiError } from '../../api/client';
import { CTA } from '../../components/ui/primitives';
import { useAuth } from '../../auth/useAuth';
import { safeNext } from '../../auth/next';
import { Alert, AuthLayout, Field, PasswordField } from './AuthLayout';
import { describeAuthError } from './messages';

export default function Login() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { status } = useAuth();
  const next = safeNext(params.get('next'));

  const [email, setEmail] = useState(params.get('email') ?? '');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  if (status === 'authenticated') return <Navigate to={next} replace />;

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await api.login(email.trim(), password);
      navigate(next, { replace: true });
    } catch (err) {
      const code = err instanceof ApiError ? err.code : undefined;
      if (code === 'email_not_verified') {
        // They proved the password; the server has already sent a fresh code.
        navigate(`/verify?email=${encodeURIComponent(email.trim())}&sent=1`, { replace: true });
        return;
      }
      setError(describeAuthError(code));
    } finally {
      setBusy(false);
    }
  }

  return (
    <AuthLayout
      eyebrow="Sign in"
      title={<>Welcome <em>back</em></>}
      sub="Sign in to see your builds and start new ones."
    >
      {params.get('reset') === '1' && (
        <Alert kind="success">Your password has been reset. Sign in with the new one.</Alert>
      )}
      {params.get('deleted') === '1' && (
        <Alert kind="info">Your account and everything in it has been deleted.</Alert>
      )}
      <form className="auth-form" onSubmit={onSubmit} noValidate>
        <Field
          label="Email" type="email" name="email" autoComplete="email" required
          value={email} onChange={e => setEmail(e.target.value)} invalid={!!error}
        />
        <PasswordField
          label="Password" name="password" autoComplete="current-password" required
          value={password} onChange={e => setPassword(e.target.value)} invalid={!!error}
        />
        {error && <Alert kind="error">{error}</Alert>}
        <div className="auth-submit">
          <CTA type="submit" disabled={busy || !email || !password} icon={<ArrowRight size={14} />}>
            {busy ? 'Signing in…' : 'Sign in'}
          </CTA>
        </div>
      </form>
      <div className="auth-links">
        <Link className="auth-link" to={`/forgot-password${email ? `?email=${encodeURIComponent(email)}` : ''}`}>
          Forgot password?
        </Link>
        <span>New here? <Link className="auth-link" to="/register">Create an account</Link></span>
      </div>
    </AuthLayout>
  );
}
