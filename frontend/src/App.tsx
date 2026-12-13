import { useState, lazy, Suspense } from 'react';
import { Routes, Route, useLocation, matchPath } from 'react-router-dom';
import { AnimatePresence, motion } from 'framer-motion';
import { routeTransition } from './lib/motion';
import { Sidebar } from './components/layout/Sidebar';
import { MobileBar } from './components/layout/MobileBar';
import { FloatingStatus } from './components/layout/FloatingStatus';
import { useMediaQuery } from './hooks/useMediaQuery';

import { RequireAuth } from './auth/RequireAuth';
import { RequireAdmin } from './auth/RequireAdmin';
import { useAuth } from './auth/useAuth';
import NotFound from './pages/NotFound';
import { ErrorBoundary } from './components/shared/ErrorBoundary';

// Pages
import Landing       from './pages/Landing';
import Dashboard     from './pages/Dashboard';
import NewBuild      from './pages/NewBuild';
import BuildProgress from './pages/BuildProgress';
import ProjectDetail from './pages/ProjectDetail';
import Account       from './pages/Account';
import Login          from './pages/auth/Login';
import Register       from './pages/auth/Register';
import VerifyEmail    from './pages/auth/VerifyEmail';
import ForgotPassword from './pages/auth/ForgotPassword';
import ResetPassword  from './pages/auth/ResetPassword';
import GroqKeySetup   from './pages/auth/GroqKeySetup';
import Explore        from './pages/Explore';
import ExploreDetail  from './pages/ExploreDetail';
import Legal          from './pages/legal/Legal';
/**
 * Statistics is the only route that pulls in Recharts, and Recharts is the
 * single largest thing in the bundle. Split out, it stops being downloaded and
 * parsed by everyone who never opens the page — which, on a build tool, is
 * most sessions.
 */
const Statistics = lazy(() => import('./pages/Statistics'));

/**
 * Admin is split for a different reason: almost nobody is an admin, so for
 * almost every session this chunk is never fetched at all. Splitting it also
 * keeps the console's markup out of the bundle a non-admin downloads — the
 * routes it calls 404 for them regardless, but there is no reason to ship the
 * page that calls them.
 */
const Admin = lazy(() => import('./pages/Admin'));

/**
 * Route names for the mobile bar. With the sidebar closed nothing else on a
 * scrolled page says which screen you are on, and the page's own `<h1>` is
 * often above the fold and gone.
 */
const ROUTE_TITLES: Array<[string, string]> = [
  ['/dashboard',    'Dashboard'],
  ['/build/:id',    'Build progress'],
  ['/build',        'New build'],
  ['/projects/:id', 'Build report'],
  ['/stats',        'Statistics'],
  ['/account',      'Account'],
  ['/explore/:id',  'Project'],
  ['/explore',      'Explore'],
  ['/admin',        'Admin'],
];

/**
 * Screens that stand alone, with no sidebar or mobile bar: the landing page
 * and the sign-in flow. Everything else is the app, and needs an account.
 */
const CHROMELESS = new Set([
  '/', '/login', '/register', '/verify', '/forgot-password', '/reset-password',
  '/setup-key', '/terms', '/privacy', '/aup',
]);

/**
 * Phase 32: the public gallery works signed out, so for a visitor it is
 * chromeless like the landing page — a sidebar of links to pages that would
 * all bounce them to /login is not navigation. A signed-in user sees it inside
 * the app, with the sidebar, like any other page.
 */
export function isPublicPath(pathname: string): boolean {
  return pathname === '/explore' || pathname.startsWith('/explore/');
}

function routeTitle(pathname: string): string {
  const hit = ROUTE_TITLES.find(([pattern]) => matchPath(pattern, pathname));
  return hit ? hit[1] : 'Srezix';
}

/** Must stay in step with the drawer breakpoint in Sidebar.css / MobileBar.css. */
const DRAWER_QUERY = '(max-width: 899px)';

export default function App() {
  const location = useLocation();
  // Named for its first use; it now covers every chromeless screen.
  const { status } = useAuth();
  const isLanding = CHROMELESS.has(location.pathname)
    || (isPublicPath(location.pathname) && status !== 'authenticated');
  const isDrawer = useMediaQuery(DRAWER_QUERY);

  /**
   * The drawer stores the route it was opened on rather than a bare boolean,
   * so navigating anywhere closes it as a consequence of the route changing —
   * no effect watching `location` and calling setState during a commit.
   */
  const [openedAt, setOpenedAt] = useState<string | null>(null);
  const navOpen = isDrawer && !isLanding && openedAt === location.pathname;

  const closeNav = () => setOpenedAt(null);

  return (
    <div className="layout-container">
      {!isLanding && (
        <Sidebar
          open={navOpen}
          onClose={closeNav}
          isDrawer={isDrawer}
        />
      )}

      {/* The drawer's dismiss target and its backdrop. Rendered whenever the
          sidebar is a drawer — not only while open — so it can fade out as
          well as in; `--open` drives both opacity and pointer-events. Above
          the breakpoint it is not rendered at all. */}
      {isDrawer && !isLanding && (
        <div
          className={`nav-scrim${navOpen ? ' nav-scrim--open' : ''}`}
          onClick={closeNav}
          aria-hidden
        />
      )}

      {/* `.main-content` is the scroll container, so the sticky bar has to
          live inside it. Only the routed content below is inert — the toggle
          itself stays reachable, and becomes the close control while open. */}
      <main className="main-content" style={isLanding ? { padding: 0 } : undefined}>
        {!isLanding && (
          <MobileBar
            title={routeTitle(location.pathname)}
            navOpen={navOpen}
            onOpen={() => setOpenedAt(navOpen ? null : location.pathname)}
          />
        )}

        {/* Everything behind an open drawer is unreachable to pointer,
            keyboard and assistive tech alike — the focus trap handles Tab,
            `inert` handles the rest. */}
        <div className="route-slot" inert={navOpen}>
          {/* A panel at the page's own height, so the split chunk landing does
              not collapse the layout and bounce it back. */}
          <Suspense fallback={<div className="route-fallback" aria-busy />}>
          {/*
            Route transition.

            `mode="wait"` — the outgoing page finishes leaving before the
            incoming one starts. The alternative, cross-fading them, requires
            stacking both pages absolutely for the overlap, and every page here
            is a normal-flow document of unknown height; absolutely positioning
            them collapses the scroll container mid-navigation and the page
            jumps. Sequential is the correct trade, and it is only affordable
            because the exit is 80ms of opacity with no movement.

            `initial={false}` suppresses the enter animation on first paint, so
            a cold load renders the first screen immediately rather than fading
            it in after the bundle has already made the user wait.

            Keyed on `pathname` so it fires per screen — not on search or hash
            changes, which are the same screen filtering itself.
          */}
          <AnimatePresence mode="wait" initial={false}>
            <motion.div
              key={location.pathname}
              variants={routeTransition}
              initial="hidden"
              animate="visible"
              exit="exit"
            >
              {/* `location` is pinned to the key so the outgoing page keeps
                  rendering its own route while it animates out, instead of
                  instantly re-rendering as the new route and fading that. */}
              <ErrorBoundary resetKey={location.pathname}>
              <Routes location={location}>
                <Route path="/"                element={<Landing />}        />
                <Route path="/login"           element={<Login />}          />
                <Route path="/register"        element={<Register />}       />
                <Route path="/verify"          element={<VerifyEmail />}    />
                <Route path="/forgot-password" element={<ForgotPassword />} />
                <Route path="/reset-password"  element={<ResetPassword />}  />
                <Route path="/setup-key"       element={<GroqKeySetup />}   />
                {/* Phase 35: read before an account exists, so public. */}
                <Route path="/terms"           element={<Legal doc="terms" />}   />
                <Route path="/privacy"         element={<Legal doc="privacy" />} />
                <Route path="/aup"             element={<Legal doc="aup" />}     />
                {/* Public (Phase 32): no RequireAuth. The API behind them is
                    anonymous too, and rate-limited per IP. */}
                <Route path="/explore"         element={<Explore />}        />
                <Route path="/explore/:id"     element={<ExploreDetail />}  />
                <Route path="/dashboard"    element={<RequireAuth><Dashboard /></RequireAuth>}     />
                <Route path="/build"        element={<RequireAuth><NewBuild /></RequireAuth>}      />
                <Route path="/build/:id"    element={<RequireAuth><BuildProgress /></RequireAuth>} />
                <Route path="/projects/:id" element={<RequireAuth><ProjectDetail /></RequireAuth>} />
                <Route path="/stats"        element={<RequireAuth><Statistics /></RequireAuth>}    />
                <Route path="/account"      element={<RequireAuth><Account /></RequireAuth>}       />
                {/* `RequireAdmin` renders the same NotFound an unknown URL
                    gets, so a non-admin cannot tell the route exists — the
                    same answer `require_admin` gives on the server (404, not
                    403). The page is not the security boundary; the API is. */}
                <Route path="/admin"        element={<RequireAdmin><Admin /></RequireAdmin>}       />
                <Route path="*"             element={<NotFound />} />
              </Routes>
              </ErrorBoundary>
            </motion.div>
          </AnimatePresence>
          </Suspense>
        </div>
      </main>

      {/* Not on the landing page: the pill sat over its content (critique
          F13), and a visitor deciding whether to try the product has no use
          for the backend's health. The app screens keep it. */}
      {location.pathname !== '/' && <FloatingStatus />}
    </div>
  );
}
