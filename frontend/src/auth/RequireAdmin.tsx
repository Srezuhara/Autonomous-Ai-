import type { ReactNode } from 'react';
import { useAuth } from './useAuth';
import NotFound from '../pages/NotFound';

/**
 * Wraps the admin console.
 *
 * **It renders the 404 page rather than redirecting**, and that is the whole
 * point: `deps.require_admin` answers 404 and not 403 on the server, because a
 * 403 confirms the route exists. The UI keeps the same story. A signed-in
 * ordinary user, and an anonymous visitor, both get exactly what an unknown URL
 * gives them — no redirect to login, which would say "there is something here,
 * sign in for it".
 *
 * This is NOT a security boundary. Every route the page calls is behind
 * `require_admin`, and a determined non-admin can render this component by
 * editing their own JavaScript; they still get 404 from every request it makes.
 * What this does is stop the console being *discoverable*.
 *
 * `loading` renders the neutral panel, never the 404 — otherwise every admin
 * would see "not found" flash while their session resolves.
 */
export function RequireAdmin({ children }: { children: ReactNode }) {
  const { status, user, isAdmin } = useAuth();

  if (status === 'loading') {
    return <div className="route-fallback" aria-busy />;
  }
  // `isAdmin` and not `user.role`: AuthContext already derives it (and has a
  // fallback for a session shape that omits the flag), so re-deriving it here
  // would be a second definition of "admin" free to drift from the first.
  if (!user || !isAdmin) {
    return <NotFound />;
  }
  return <>{children}</>;
}
