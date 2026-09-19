import { Link } from 'react-router-dom';
import { useAuth } from '../auth/useAuth';

/**
 * The 404 page.
 *
 * There was no catch-all route before Phase 30: an unknown URL matched nothing
 * and rendered an empty shell. It is added here because the admin console needs
 * "not found" to be a real, specific thing — `RequireAdmin` renders exactly
 * this, so a non-admin opening `/admin` cannot tell the difference between a
 * route they may not have and a route that was never there. That property is
 * worth nothing if the "normal" answer is a blank page.
 */
export default function NotFound() {
  // Phase 32: a signed-out visitor can now reach real pages (the gallery), so
  // "go to the dashboard" would send them to a login screen. Home is `/`.
  const { status } = useAuth();
  const signedIn = status === 'authenticated';
  return (
    <div className="page-head">
      <h1 className="page-head__title">Not found</h1>
      <p className="page-head__sub">
        There is nothing at this address. It may have moved, or the link may be
        wrong.
      </p>
      <p>
        {signedIn
          ? <Link to="/dashboard" className="chip">Go to the dashboard</Link>
          : <Link to="/" className="chip">Go to the home page</Link>}
      </p>
    </div>
  );
}
