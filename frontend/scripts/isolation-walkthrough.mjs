// Real-browser check of Phase 28 isolation and the admin surface, against a
// REAL backend — Part 2 of docs/BROWSER_E2E_CHECKLIST.md, automated.
//
//   node scripts/isolation-walkthrough.mjs <server log file> [screenshot dir]
//
// Needs an admin account: ADMIN_EMAIL / ADMIN_PASSWORD, or MATRIX_EMAIL /
// MATRIX_PASSWORD (environment or ../.env). The admin must own at least one
// downloadable build (create-admin --claim-legacy gives it the old ones).
//
// A second, ordinary user is registered as a throwaway and DELETED at the end,
// so this is safe against the real database. It spends no Groq tokens, but it
// waits ~70 s to prove the download link expires. WALK_BASE and API_BASE pick
// the site and the backend (defaults: the Vite dev server and :8000).
// Exit code 0 = every step passed.
import { chromium } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const [logPath, shotsArg] = process.argv.slice(2);
if (!logPath) {
  console.error('usage: node scripts/isolation-walkthrough.mjs <server log file> [screenshot dir]');
  process.exit(2);
}
const shots = shotsArg ?? path.join(process.cwd(), 'test-results', 'isolation-walkthrough');
fs.mkdirSync(shots, { recursive: true });

const BASE = process.env.WALK_BASE ?? 'http://localhost:5173';
const API = process.env.API_BASE ?? 'http://localhost:8000';

function fromDotEnv(name) {
  for (const file of ['../.env', '.env']) {
    if (!fs.existsSync(file)) continue;
    const m = fs.readFileSync(file, 'utf8').match(new RegExp(`^${name}=(.*)$`, 'm'));
    if (m) return m[1].trim().replace(/^["']|["']$/g, '');
  }
  return undefined;
}
const envOr = (...names) => names.map(n => process.env[n] ?? fromDotEnv(n)).find(Boolean);
const adminEmail = envOr('ADMIN_EMAIL', 'MATRIX_EMAIL');
const adminPassword = envOr('ADMIN_PASSWORD', 'MATRIX_PASSWORD');
if (!adminEmail || !adminPassword) {
  console.error('set ADMIN_EMAIL / ADMIN_PASSWORD (or MATRIX_* in .env) to an admin account');
  process.exit(2);
}

const userEmail = `iso${Date.now()}@example.com`;
const userPassword = 'correct horse battery';
const results = [];
const ok = (name, cond, detail = '') => results.push([cond ? 'PASS' : 'FAIL', name, detail]);
const shot = (page, name) => page.screenshot({ path: path.join(shots, name) });
// Routes animate out and then in; wait for the new screen, not just the URL.
const screenReady = (page, heading) => page.getByRole('heading', { name: heading }).first().waitFor();

async function apiLogin(email, password) {
  const r = await fetch(`${API}/auth/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  return r.ok ? (await r.json()).access_token : null;
}
const apiGet = (p, token) =>
  fetch(`${API}${p}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });

function latestCode(email) {
  const log = fs.readFileSync(logPath, 'utf8');
  const blocks = log.split('[EMAIL_BACKEND=console').filter(b => b.includes(email));
  const m = blocks.length ? blocks[blocks.length - 1].match(/\b(\d{6})\b/) : null;
  return m ? m[1] : null;
}
async function waitForCode(page, email) {
  let code = null;
  for (let i = 0; i < 30 && !code; i++) {
    code = latestCode(email);
    if (!code) await page.waitForTimeout(500);
  }
  return code;
}
// The JSON body of the next GET the SPA makes to a path (e.g. the build list).
const nextJson = (page, re) =>
  page.waitForResponse(r => r.request().method() === 'GET' && re.test(new URL(r.url()).pathname + new URL(r.url()).search))
    .then(r => r.json().catch(() => null));

async function signIn(page, email, password, next = '/dashboard') {
  await page.goto(`${BASE}${next}`);
  await page.waitForURL(/\/login/);
  await screenReady(page, /welcome back/i);
  await page.getByLabel('Email', { exact: true }).fill(email);
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: /sign in/i }).click();
}

const browser = await chromium.launch();
const consoleErrors = [];
const watch = page => {
  page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });
  page.on('pageerror', e => consoleErrors.push('Uncaught: ' + e.message));
  return page;
};
const adminCtx = await browser.newContext({ viewport: { width: 1280, height: 860 }, acceptDownloads: true });
const userCtx = await browser.newContext({ viewport: { width: 1280, height: 860 } });   // "incognito"
const admin = watch(await adminCtx.newPage());
const user = watch(await userCtx.newPage());

let downloadUrl = null;
let linkIssuedAt = 0;
let adminBuildId = null;
let userDeleted = false;

try {
  // 24.2 — the API docs carry the release version.
  const spec = await (await fetch(`${API}/openapi.json`)).json();
  ok('24.2 /docs (openapi) version is 2.3.0', spec.info?.version === '2.3.0', spec.info?.version);

  // 28.1 / 28.2 — sign in as admin through ?next=, and see the claimed builds.
  const adminList = nextJson(admin, /^\/projects\/?\?/);
  await signIn(admin, adminEmail, adminPassword);
  await admin.waitForURL(/\/dashboard$/);
  ok('28.1/28.2 admin signs in via ?next= and lands on /dashboard', admin.url().endsWith('/dashboard'), admin.url());
  const list = await adminList;
  ok('28.2 the dashboard lists the admin\'s claimed builds', (list?.projects?.length ?? 0) > 0, `listed ${list?.projects?.length}`);
  await admin.waitForTimeout(1200);
  await shot(admin, '01-admin-dashboard.png');

  const adminToken = await apiLogin(adminEmail, adminPassword);
  const all = await (await apiGet('/projects/?limit=500', adminToken)).json();
  ok('28.2 the admin owns the 97 legacy builds (API)', all.total >= 97, `total=${all.total}`);
  const done = all.projects.find(p => ['done', 'done_with_context'].includes(p.status));
  adminBuildId = done?.build_id ?? all.projects[0]?.build_id;

  // 28.3 — a reload keeps the admin signed in.
  await admin.reload();
  await admin.waitForTimeout(1500);
  ok('28.3 F5 keeps the admin signed in', admin.url().endsWith('/dashboard'), admin.url());

  // 28.4 — Download ZIP: POST download-link, then a navigation with ?token=.
  if (!done) {
    ok('28.4 a downloadable build exists to test with', false, 'no build in done/done_with_context');
  } else {
    await admin.goto(`${BASE}/projects/${done.build_id}`);
    await admin.locator('#download-zip-btn').waitFor();
    const linkResp = admin.waitForResponse(r => r.url().includes(`/projects/${done.build_id}/download-link`));
    const dl = admin.waitForEvent('download');
    await admin.locator('#download-zip-btn').click();
    const link = await (await linkResp).json();
    linkIssuedAt = Date.now();
    const file = await dl;
    const saved = path.join(shots, 'download.zip');
    await file.saveAs(saved);
    const head = fs.readFileSync(saved).subarray(0, 2).toString('latin1');
    ok('28.4 Download ZIP delivers a zip (POST download-link → GET ?token=)',
      file.suggestedFilename().endsWith('.zip') && head === 'PK' && link.url.includes('/download?token='),
      `${file.suggestedFilename()} magic=${head} url=${link.url.slice(0, 40)}`);
    downloadUrl = `${API}${link.url}`;
    await shot(admin, '02-admin-project.png');
  }

  // 28.6 / 28.7 — a second user registers in their own browser context.
  await user.goto(`${BASE}/register`);
  await screenReady(user, /start building/i);
  await user.getByLabel('Email', { exact: true }).fill(userEmail);
  await user.getByLabel('Password', { exact: true }).fill(userPassword);
  await user.getByRole('button', { name: /create account/i }).click();
  await user.waitForURL(/\/verify\?/);
  await screenReady(user, /check your/i);
  ok('28.6 second user: create account → Check your inbox', user.url().includes('/verify?email='));
  const code = await waitForCode(user, userEmail);
  ok('28.7 their verification code is in the server log', !!code);
  await user.getByLabel('Verification code').fill(code ?? '000000');
  await user.getByRole('button', { name: /verify/i }).click();
  // Since Phase 29 a verified account with no Groq key is held at /setup-key
  // (?next=/dashboard) and never fetches /projects. Give it a real key the way
  // a new user would, so the empty-dashboard check below reads THEIR list.
  await user.waitForURL(/\/setup-key/);
  await screenReady(user, /add your groq key/i);
  const gateKey = envOr('GATE_KEY', 'GROQ_API_KEY');
  if (!gateKey) throw new Error('set GATE_KEY, or GROQ_API_KEY in ../.env: the second user needs a key to reach a dashboard');
  const userList = nextJson(user, /^\/projects\/?\?/);
  await user.getByLabel('Groq API key').fill(gateKey);
  await user.getByRole('button', { name: /check and continue/i }).click();
  await user.waitForURL(/\/dashboard/, { timeout: 60_000 });
  const theirs = await userList;
  ok('28.7 their dashboard is empty — none of the admin\'s builds', theirs?.total === 0 && theirs.projects.length === 0,
    `total=${theirs?.total}`);
  await user.waitForTimeout(1200);
  await shot(user, '03-user-dashboard-empty.png');

  // 28.8 — the admin's build URL, pasted into the user's window: Not found.
  if (adminBuildId) {
    await user.goto(`${BASE}/projects/${adminBuildId}`);
    await screenReady(user, /build not found/i);
    const leaked = (await user.content()).includes(done?.prompt?.slice(0, 40) ?? ' ');
    ok('28.8 admin\'s build URL in the user\'s window → Build not found', !leaked);
    await shot(user, '04-user-not-found.png');
    const userToken = await apiLogin(userEmail, userPassword);
    const codes = await Promise.all([
      apiGet(`/projects/${adminBuildId}`, userToken),
      apiGet(`/jobs/${adminBuildId}/status`, userToken),
      apiGet(`/projects/${adminBuildId}/download`, userToken),
    ]).then(rs => rs.map(r => r.status));
    ok('28.8 the same build over the API → 404 on detail, status and download', codes.every(c => c === 404), codes.join(','));
    const linkForeign = await fetch(`${API}/projects/${adminBuildId}/download-link`, {
      method: 'POST', headers: { Authorization: `Bearer ${userToken}` },
    });
    ok('28.8 the user cannot mint a download link for it', linkForeign.status === 404, String(linkForeign.status));

    // 28.14 — the admin surface: 200 with the docker sandbox for the admin, 404 for anyone else.
    const ah = await apiGet('/admin/health', adminToken);
    const ahBody = ah.ok ? await ah.json() : {};
    ok('28.14 admin → /admin/health 200 with sandbox.backend = docker',
      ah.status === 200 && ahBody.sandbox?.backend === 'docker', `${ah.status} ${JSON.stringify(ahBody.sandbox)}`);
    const uh = await apiGet('/admin/health', userToken);
    ok('28.14 ordinary user → /admin/health 404', uh.status === 404, String(uh.status));
    const anon = await apiGet('/admin/health');
    ok('28.14 anonymous → /admin/health is not 200', anon.status !== 200, String(anon.status));
  }

  // 28.9 — the user's statistics count only their own builds.
  const statsBody = nextJson(user, /^\/stats(\?|$)/);
  await user.getByRole('link', { name: 'Statistics' }).click();
  await user.waitForURL(/\/stats/);
  const st = await statsBody;
  ok('28.9 the user\'s Statistics count 0 builds', st?.total_builds === 0, `total_builds=${st?.total_builds}`);
  await user.waitForTimeout(1000);
  await shot(user, '05-user-stats.png');

  // 28.12 — "Sign out everywhere" reaches another device (a separate context,
  // not a second tab: tabs share the cookie, so a tab proves nothing).
  const deviceCtx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  const device = watch(await deviceCtx.newPage());
  await signIn(device, userEmail, userPassword);
  await device.waitForURL(/\/dashboard$/);
  await user.goto(`${BASE}/account`);
  await user.getByRole('heading', { name: 'Your account' }).waitFor();
  await user.getByRole('button', { name: /sign out everywhere/i }).click();
  await user.waitForURL(/\/login/);
  // Next request on the other device: a client-side navigation, no reload.
  await device.getByRole('link', { name: 'Statistics' }).click();
  await device.waitForURL(/\/login/, { timeout: 10_000 }).catch(() => {});
  ok('28.12 sign out everywhere → the other device\'s next request lands on Sign in',
    device.url().includes('/login'), device.url());
  await shot(device, '06-other-device-signed-out.png');
  await deviceCtx.close();

  // 28.10 — signed out, the landing page shows no builds.
  await user.goto(`${BASE}/`);
  await user.waitForTimeout(1500);
  ok('28.10 signed out, the landing page has no "Your builds" section', (await user.locator('#builds').count()) === 0);

  // 28.5 — the download link from 28.4 is dead after a minute.
  if (downloadUrl) {
    const wait = linkIssuedAt + 70_000 - Date.now();
    if (wait > 0) await user.waitForTimeout(wait);
    const late = await fetch(downloadUrl);
    ok('28.5 the download link is refused after 70 s (401)', late.status === 401, String(late.status));
  }

  // 28.13 — delete the throwaway user: the notice, then no sign-in.
  await signIn(user, userEmail, userPassword, '/account');
  await user.waitForURL(/\/account/);
  await user.getByRole('button', { name: /delete my account/i }).click();
  await user.getByLabel('Confirm with your password').fill(userPassword);
  await user.getByRole('button', { name: /delete account and all builds/i }).click();
  await user.waitForURL(/\/login\?deleted=1/);
  await screenReady(user, /welcome back/i);
  userDeleted = true;
  ok('28.13 account deleted → sign-in with notice', /deleted/i.test(await user.content()));
  ok('28.13 a deleted account cannot sign in (API)', (await apiLogin(userEmail, userPassword)) === null);
  const still = await (await apiGet('/projects/?limit=500', await apiLogin(adminEmail, adminPassword))).json();
  ok('28.13 the admin\'s builds are untouched', still.total === all.total, `${still.total} vs ${all.total}`);
} catch (err) {
  ok('walkthrough ran to the end', false, String(err).slice(0, 300));
  await shot(user, '99-failure-user.png').catch(() => {});
  await shot(admin, '99-failure-admin.png').catch(() => {});
}

// Never leave the throwaway user behind, even after a failure.
if (!userDeleted) {
  const t = await apiLogin(userEmail, userPassword);
  if (t) {
    await fetch(`${API}/auth/me`, {
      method: 'DELETE', headers: { Authorization: `Bearer ${t}`, 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: userPassword }),
    }).catch(() => {});
  }
}

// 401s are expected: the app probes the session before anyone signs in, and
// the signed-out device's request is refused by design. 404s are the point of 28.8.
const unexpected = consoleErrors.filter(e => !/401|404|Unauthorized|Not Found|Failed to load resource/i.test(e));
ok('no unexpected console errors', unexpected.length === 0, unexpected.join(' || ').slice(0, 400));

await browser.close();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? '  — ' + d : ''}`);
console.log(`\n${results.filter(r => r[0] === 'PASS').length}/${results.length} passed — screenshots in ${shots}`);
process.exit(results.some(r => r[0] === 'FAIL') ? 1 : 0);
