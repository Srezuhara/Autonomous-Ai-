import { Link, useLocation } from 'react-router-dom';
import { Zap } from 'lucide-react';
import { useAuth } from '../../auth/useAuth';
import './PublicHeader.css';

/**
 * The header a signed-out visitor sees on the public gallery (Phase 32).
 *
 * Renders nothing for a signed-in user: they have the sidebar, and a second
 * navigation bar above the page would be two answers to "where am I". The
 * sign-in link carries `next`, so signing in returns to the exact page.
 */
export function PublicHeader() {
  const { status } = useAuth();
  const location = useLocation();
  if (status === 'authenticated') return null;

  const next = encodeURIComponent(location.pathname + location.search);
  return (
    <header className="public-header">
      <Link to="/" className="brand" aria-label="AppBuilder home">
        <span className="brand__mark" aria-hidden>
          <Zap size={15} strokeWidth={2.25} />
        </span>
        <span className="brand__text">
          <span className="brand__name">AppBuilder</span>
          <span className="brand__meta">gallery</span>
        </span>
      </Link>
      {status === 'anonymous' && (
        <nav className="public-header__actions" aria-label="Account">
          <Link to={`/login?next=${next}`} className="btn btn-ghost">Sign in</Link>
          <Link to="/register" className="btn btn-primary">Create account</Link>
        </nav>
      )}
    </header>
  );
}
