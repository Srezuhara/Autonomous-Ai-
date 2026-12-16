#!/usr/bin/env node
/**
 * Deploy preflight for the SPA on Vercel (Phase 34).
 *
 * Two manual values decide whether a Vercel deploy works, and both are
 * SILENT when wrong:
 *
 *   1. `API_HOSTNAME` in vercel.json. Left as the placeholder, every rewrite
 *      points at a host that does not exist: the page loads, and every API
 *      call fails.
 *   2. `VITE_WS_URL` in the Vercel project. A rewrite cannot carry a
 *      WebSocket upgrade, so without it the progress socket dials Vercel and
 *      every build looks hung with no progress.
 *
 * So the build refuses to finish when either is wrong. Vercel sets VERCEL=1
 * during its builds; locally the check reports and exits 0, so `npm run build`
 * on a laptop is unaffected.
 *
 * Usage:
 *   node frontend/scripts/check-vercel-config.mjs                 # check
 *   node frontend/scripts/check-vercel-config.mjs --set-host HOST # fill in
 *
 * VERCEL_CONFIG overrides the vercel.json path (the tests use it).
 */
import { readFileSync, writeFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const PLACEHOLDER = 'API_HOSTNAME';
const here = dirname(fileURLToPath(import.meta.url));
const configPath = process.env.VERCEL_CONFIG || resolve(here, '..', '..', 'vercel.json');

const config = JSON.parse(readFileSync(configPath, 'utf8'));
const apiRewrites = config.rewrites.filter((r) => /^https?:\/\//.test(r.destination));

/** The Content-Security-Policy entry of the catch-all headers rule, if any. */
function cspHeader() {
  for (const rule of config.headers || []) {
    for (const h of rule.headers || []) {
      if (h.key.toLowerCase() === 'content-security-policy') return h;
    }
  }
  return null;
}

const args = process.argv.slice(2);
if (args[0] === '--set-host') {
  const host = (args[1] || '').replace(/^https?:\/\//, '').replace(/\/+$/, '');
  if (!/^[a-z0-9.-]+(:\d+)?$/i.test(host) || host === PLACEHOLDER) {
    console.error(`--set-host needs a bare hostname like api.example.com, got "${args[1] ?? ''}"`);
    process.exit(2);
  }
  for (const r of apiRewrites) {
    r.destination = r.destination.replace(/^https?:\/\/[^/]+/, `https://${host}`);
  }
  // The CSP names the API host too (connect-src, for the WebSocket).
  const csp = cspHeader();
  if (csp) {
    csp.value = csp.value.replace(/connect-src [^;]*/, `connect-src 'self' https://${host} wss://${host}`);
  }
  writeFileSync(configPath, JSON.stringify(config, null, 2) + '\n');
  console.log(`vercel.json: ${apiRewrites.length} rewrite(s) now point at https://${host}`);
  console.log(`Set VITE_WS_URL=https://${host} in the Vercel project to match.`);
  process.exit(0);
}

const problems = [];

const hasPlaceholder = apiRewrites.some((r) => r.destination.includes(PLACEHOLDER));
const hosts = new Set(apiRewrites.map((r) => new URL(r.destination.replace(/:path\*/g, 'x')).host));
if (apiRewrites.length === 0) {
  problems.push('vercel.json has no rewrites to the API; every API call would get index.html.');
}
if (hasPlaceholder) {
  problems.push(
    `vercel.json still points at the placeholder "${PLACEHOLDER}". ` +
    'Run: node frontend/scripts/check-vercel-config.mjs --set-host <your-api-host>, and commit it.',
  );
}
// Rewrites are first-match. `/stats/:path*` also matches a bare `/stats` and
// forwards it as `/stats/`, which the API answers with a redirect to its own
// host: the browser follows it cross-origin, drops the Authorization header,
// and the page reads 401 as "backend unreachable" (2026-12-13, first live
// deploy). So an exact root rule must come before its wildcard. And a source
// ending in `/` never matches on Vercel, so none may be written that way.
apiRewrites.forEach((r, i) => {
  if (r.source.length > 1 && r.source.endsWith('/')) {
    problems.push(`vercel.json rewrite source "${r.source}" ends in "/"; Vercel never matches it. Use "${r.source.slice(0, -1)}".`);
  }
  const m = /^(\/[^/:]+)\/:path\*$/.exec(r.source);
  if (!m) return;
  const exactAfter = apiRewrites.findIndex((e, j) => j > i && e.source === m[1]);
  if (exactAfter !== -1) {
    problems.push(`vercel.json: "${m[1]}" is listed after "${r.source}", which shadows it. Move "${m[1]}" above.`);
  }
});
if (hosts.size > 1) {
  problems.push(`vercel.json rewrites point at ${hosts.size} different hosts: ${[...hosts].join(', ')}.`);
}

// Security review 2026-12-15 (F8): the SPA ships with security headers. A
// CSP that lost the API host breaks the progress socket on every build, and
// one that lost frame-ancestors makes every page frameable again, so both are
// checked here rather than discovered in production.
const csp = cspHeader();
if (!csp) {
  problems.push('vercel.json has no Content-Security-Policy header; see docs/DEPLOY_VERCEL.md.');
} else {
  const v = csp.value;
  if (!/frame-ancestors 'none'/.test(v)) problems.push("the CSP must keep frame-ancestors 'none' (clickjacking).");
  if (/'unsafe-eval'/.test(v) || /script-src[^;]*'unsafe-inline'/.test(v)) {
    problems.push('the CSP must not allow unsafe-eval or inline scripts.');
  }
  for (const h of hosts) {
    if (!hasPlaceholder && !new RegExp(`connect-src[^;]*wss://${h.replace(/\./g, '\\.')}`).test(v)) {
      problems.push(`the CSP's connect-src does not allow wss://${h}; the progress socket would be blocked. Run --set-host again.`);
    }
  }
}

const ws = process.env.VITE_WS_URL || '';
let wsHost = '';
if (!ws) {
  problems.push(
    'VITE_WS_URL is not set. Add it in the Vercel project (Settings -> Environment Variables), ' +
    'e.g. https://api.example.com, or every build will look hung with no progress.',
  );
} else {
  try {
    const u = new URL(ws);
    if (!['http:', 'https:', 'ws:', 'wss:'].includes(u.protocol)) throw new Error(u.protocol);
    wsHost = u.host;
  } catch {
    problems.push(`VITE_WS_URL="${ws}" is not an absolute http(s):// or ws(s):// URL.`);
  }
}
if (wsHost && !hasPlaceholder && hosts.size === 1 && !hosts.has(wsHost)) {
  problems.push(
    `VITE_WS_URL points at ${wsHost} but vercel.json rewrites to ${[...hosts][0]}; ` +
    'the socket and the HTTP API must be the same server.',
  );
}
if (process.env.VITE_API_URL) {
  problems.push(
    'VITE_API_URL is set. Leave it unset on Vercel: the rewrites make the API same-origin, ' +
    'and a cross-origin API breaks the SameSite=strict refresh cookie.',
  );
}

const onVercel = process.env.VERCEL === '1';
if (problems.length === 0) {
  console.log(`vercel preflight: ok (API ${[...hosts][0]}, socket ${wsHost})`);
  process.exit(0);
}
for (const p of problems) console.error(`vercel preflight: ${p}`);
if (onVercel) {
  console.error('vercel preflight: refusing to build. See docs/DEPLOY_VERCEL.md.');
  process.exit(1);
}
console.error('vercel preflight: not on Vercel (VERCEL != 1), so not failing this build.');
process.exit(0);
