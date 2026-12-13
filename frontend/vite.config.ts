import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

/**
 * The API is proxied rather than called cross-origin.
 *
 * Before this, the dev server called `http://localhost:8000` directly, which
 * made every request cross-origin and put the app at the mercy of the backend's
 * CORS allowlist. That allowlist contains `http://localhost:5173` and nothing
 * else — so starting Vite on any other port, or reaching it as `127.0.0.1`
 * rather than `localhost`, blocked every request and presented as "the frontend
 * is broken" with no clue pointing at the origin.
 *
 * Proxied, requests are same-origin. The port stops mattering, `127.0.0.1` and
 * `localhost` behave identically, and CORS is out of the picture entirely.
 */
const API_TARGET = process.env.VITE_API_TARGET ?? 'http://127.0.0.1:8000'

/** Every path the backend serves. Must stay in step with api_platform/main.py. */
const API_PREFIXES = ['/projects', '/jobs', '/stats', '/health', '/docs', '/openapi.json', '/auth', '/admin', '/gallery']

/**
 * Two of those prefixes are also client-side routes: `/stats` and
 * `/projects/{id}`. The backend now serves the built SPA from `frontend/dist`,
 * so proxying a browser *navigation* to one of them returned the production
 * index.html — whose hashed asset URLs do not exist on the dev server, giving
 * a blank page and a 404 for `/assets/index-*.js`.
 *
 * `bypass` returning the URL tells Vite to handle the request itself. It fires
 * only for requests that ask for HTML, so the app's own fetch() calls — which
 * do not — still reach the backend. Same Accept-header split the backend's SPA
 * middleware uses, applied from the other end.
 *
 * `/docs` is deliberately NOT in this set: Swagger UI is HTML that genuinely
 * belongs to the backend.
 */
/**
 * `/admin` joined this set in Phase 30 and is the clearest case of the problem
 * above: it is BOTH an API prefix (`/admin/health`, `/admin/builds`, …) and a
 * client-side route. Without it here, typing `/admin` or reloading the page
 * proxied the navigation to the backend, which has no `GET /admin` — so the
 * console was reachable only by clicking the sidebar link, and a refresh broke
 * it. Caught by the e2e spec, which navigates directly; the unit tests render
 * the component and cannot see this.
 */
const SPA_ROUTE_PREFIXES = new Set(['/projects', '/stats', '/admin'])

/**
 * …with the same exception the backend makes: a path under a SPA prefix that is
 * an API endpoint a browser is *meant* to navigate to. `GET
 * /projects/{id}/download` is one — the Download ZIP button calls
 * `window.open`, an HTML navigation, so this bypass handed it the dev server's
 * index.html and the click downloaded nothing at all.
 */
const NAVIGABLE_API_SUFFIXES = ['/download']

function bypassHtmlNavigations(prefix: string) {
  if (!SPA_ROUTE_PREFIXES.has(prefix)) return undefined
  return (req: { url?: string; headers: Record<string, string | string[] | undefined> }) => {
    const accept = String(req.headers.accept ?? '')
    if (!accept.includes('text/html')) return undefined
    const path = String(req.url ?? '').split('?')[0]
    if (NAVIGABLE_API_SUFFIXES.some(suffix => path.endsWith(suffix))) return undefined
    return req.url
  }
}

/**
 * The app calls the collection roots bare (`/projects`, `/gallery`), because a
 * Vercel rewrite never matches a path ending in `/` (see vercel.json). The API
 * serves them at `/projects/` and `/gallery/`, and its slash redirect would
 * name `localhost:8000` (changeOrigin), sending the browser cross-origin
 * without its Authorization header. So the proxy maps them exactly as
 * vercel.json does.
 */
const ROOTS_SERVED_WITH_SLASH = new Set(['/projects', '/gallery'])

function toServedRoot(url: string): string {
  const [path, query] = url.split(/(?=\?)/)
  return ROOTS_SERVED_WITH_SLASH.has(path) ? `${path}/${query ?? ''}` : url
}

/**
 * The libraries every page needs, each in its own long-cached chunk. Before
 * this the entry chunk was 557 kB (over Vite's 500 kB warning) and any change
 * to app code made returning visitors download React and framer-motion again.
 *
 * Named libraries only, on purpose: a blanket `/node_modules/` group would
 * also capture Recharts, which today loads only with the lazy Statistics
 * page, and move it into the bundle EVERY visitor downloads.
 */
const VENDOR_GROUPS = [
  { name: 'react', test: /node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler|cookie|set-cookie-parser)[\\/]/, priority: 3 },
  { name: 'motion', test: /node_modules[\\/](framer-motion|motion-dom|motion-utils)[\\/]/, priority: 2 },
  { name: 'query', test: /node_modules[\\/]@tanstack[\\/]/, priority: 1 },
]

export default defineConfig({
  plugins: [react()],
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: { groups: VENDOR_GROUPS },
      },
    },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    proxy: {
      ...Object.fromEntries(
        API_PREFIXES.map(prefix => [prefix, {
          target: API_TARGET,
          changeOrigin: true,
          rewrite: toServedRoot,
          bypass: bypassHtmlNavigations(prefix),
        }])
      ),
      // The build progress socket. `ws: true` is what makes the proxy forward
      // the upgrade handshake instead of answering it as a normal request.
      '/ws': { target: API_TARGET, changeOrigin: true, ws: true },
    },
  },
})
