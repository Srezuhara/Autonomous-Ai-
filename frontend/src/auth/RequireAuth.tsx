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
 */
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
  return <>{children}</>;
}
