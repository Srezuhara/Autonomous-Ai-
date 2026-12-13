import { Link, useLocation } from 'react-router-dom';
import { useAuth } from '../../auth/useAuth';
import './PublicHeader.css';

/**
 * The header a signed-out visitor sees on the public gallery (Phase 32).
 *
 * The same bar as the landing's nav: the wordmark, a few links, the ink
 * button, and a 2px carbon rule under it.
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
      <Link to="/" className="public-header__mark" aria-label="Srezix home">Srezix</Link>
      {status === 'anonymous' && (
        <nav className="public-header__actions" aria-label="Account">
          <Link to="/explore" className="public-header__link public-header__link--wide">Explore</Link>
          <Link to={`/login?next=${next}`} className="public-header__link">Sign in</Link>
          <Link to="/register" className="btn btn-primary public-header__cta">Create account</Link>
        </nav>
      )}
    </header>
  );
}
