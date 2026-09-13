import type { ReactNode } from 'react';
import { Navigate, useLocation } from 'react-router-dom';
import { useAuth } from './useAuth';

/**
 * Wraps every page that needs an account.
 *
 *   loading     → a blank panel, never a redirect (see AuthContext)
 *   anonymous   → /login, remembering where they were headed
 *   unverified  → /verify (normally unreachable: the server issues no token
 *                 until the address is verified — this is the belt to that
 *                 braces, so a future change there cannot open the app)
 *   no Groq key → /setup-key, remembering where they were headed (Phase 29).
 *                 Account stays reachable, so someone without a key can still
 *                 sign out or delete their account.
 */
const KEY_GATE_EXEMPT = new Set(['/account']);

export function RequireAuth({ children }: { children: ReactNode }) {
  const { status, user } = useAuth();
  const location = useLocation();

  if (status === 'loading') {
    return <div className="route-fallback" aria-busy />;
  }
  if (status === 'anonymous' || !user) {
    const next = encodeURIComponent(location.pathname + location.search);
    return <Navigate to={`/login?next=${next}`} replace />;
  }
  if (!user.email_verified) {
    return <Navigate to={`/verify?email=${encodeURIComponent(user.email)}`} replace />;
  }
  if (user.groq_key?.required && !user.groq_key.ready && !KEY_GATE_EXEMPT.has(location.pathname)) {
    const next = encodeURIComponent(location.pathname + location.search);
    return <Navigate to={`/setup-key?next=${next}`} replace />;
  }
  return <>{children}</>;
}
