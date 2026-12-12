// Real-browser check of the two roles and of whose Groq key is whose, against
// a REAL backend and REAL Groq.
//
//   node scripts/roles-walkthrough.mjs <server log file> [screenshot dir]
//
// Three people, each in their own browser context:
//   * the ADMIN   (ADMIN_* or MATRIX_* in ../.env): builds on the operator's key pool;
//   * the MEMBER  (MEMBER_* or REFINE_* in ../.env): an ordinary user with their own key;
//   * a NEW USER, registered here, who adds a key through the gate and is
//     DELETED at the end. Saving its key spends a few dozen Groq tokens. The key
//     it saves is GATE_KEY, else GROQ_API_KEY from ../.env.
//
// What it proves:
//   * the admin sees the console and only key STATE + last four of a user's key;
//     no route hands anyone another person's key;
//   * a user sees no console (404 page, 404 API) and only their own last four;
//   * a user with no key is refused a build: the operator's pool is never a fallback;
//   * no Groq key (anything shaped gsk_..., and the operator's keys by value)
//     reaches any browser, and none is written to the server log.
// Signs nobody out (a running build may share the admin's account). No key is
// ever printed. Exit code 0 = every step passed.
import { chromium } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const [logPath, shotsArg] = process.argv.slice(2);
if (!logPath) {
  console.error('usage: node scripts/roles-walkthrough.mjs <server log file> [screenshot dir]');
  process.exit(2);
}
const shots = shotsArg ?? path.join(process.cwd(), 'test-results', 'roles-walkthrough');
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
const admin = { email: envOr('ADMIN_EMAIL', 'MATRIX_EMAIL'), password: envOr('ADMIN_PASSWORD', 'MATRIX_PASSWORD') };
const member = { email: envOr('MEMBER_EMAIL', 'REFINE_EMAIL'), password: envOr('MEMBER_PASSWORD', 'REFINE_PASSWORD') };
const newKey = envOr('GATE_KEY', 'GROQ_API_KEY');
if (!admin.email || !member.email || !newKey) {
  console.error('needs ADMIN_*/MATRIX_*, MEMBER_*/REFINE_* and GATE_KEY or GROQ_API_KEY');
  process.exit(2);
}
// The operator's pool: GROQ_API_KEY and GROQ_API_KEY_1.. (llm_client reads the same names).
const operatorKeys = [fromDotEnv('GROQ_API_KEY'),
  ...Array.from({ length: 20 }, (_, i) => fromDotEnv(`GROQ_API_KEY_${i + 1}`))].filter(Boolean);
const KEY_SHAPE = /gsk_[A-Za-z0-9]{8,}/;

const fresh = { email: `roles${Date.now()}@example.com`, password: 'correct horse battery' };
const results = [];
const ok = (name, cond, detail = '') => results.push([cond ? 'PASS' : 'FAIL', name, detail]);
const shot = (page, name) => page.screenshot({ path: path.join(shots, name) });
const screenReady = (page, heading) => page.getByRole('heading', { name: heading }).first().waitFor();
const logSince = fs.existsSync(logPath) ? fs.statSync(logPath).size : 0;

function latestCode(addr) {
  const log = fs.readFileSync(logPath, 'utf8');
  const blocks = log.split('[EMAIL_BACKEND=console').filter(b => b.includes(addr));
  const m = blocks.length ? blocks[blocks.length - 1].match(/\b(\d{6})\b/) : null;
  return m ? m[1] : null;
}
// Every API body any person received, by person, for the leak scans.
const seen = { admin: [], member: [], fresh: [] };
const api = async (who, method, p, token, body) => {
  const r = await fetch(`${API}${p}`, {
    method,
    headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await r.text();
  seen[who].push(text);
  let json = null; try { json = JSON.parse(text); } catch { /* not json */ }
  return { status: r.status, json };
};
const apiLogin = async (who, cred) => (await api(who, 'POST', '/auth/login', null, cred)).json?.access_token ?? null;

const browser = await chromium.launch();
const consoleErrors = [];
async function personPage(who) {
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
  const page = await ctx.newPage();
  page.on('console', m => { if (m.type() === 'error') consoleErrors.push(`${who}: ${m.text()}`); });
  page.on('pageerror', e => consoleErrors.push(`${who}: Uncaught ${e.message}`));
  page.on('response', async r => {
    if (!['fetch', 'xhr'].includes(r.request().resourceType())) return;
    seen[who].push(await r.text().catch(() => ''));
  });
  return { ctx, page };
}
async function signInUI(page, cred, next = '/dashboard') {
  await page.goto(`${BASE}${next}`);
  await page.waitForURL(/\/login/);
  await screenReady(page, /welcome back/i);
  await page.getByLabel('Email', { exact: true }).fill(cred.email);
  await page.getByLabel('Password', { exact: true }).fill(cred.password);
  await page.getByRole('button', { name: /sign in/i }).click();
}
const ADMIN_API = ['/admin/builds', '/admin/users', '/admin/integrity', '/admin/metrics', '/admin/health'];

let freshDeleted = false;
try {
  // ── The ADMIN ───────────────────────────────────────────────────────────────
  const A = await personPage('admin');
  await signInUI(A.page, admin);
  await A.page.waitForURL(/\/dashboard/);
  const adminLink = A.page.getByRole('link', { name: 'Admin' });
  await adminLink.waitFor({ timeout: 15_000 });
  ok('ADMIN: the sidebar offers Admin', await adminLink.isVisible());
  await adminLink.click();
  await A.page.waitForURL(/\/admin$/);
  await screenReady(A.page, /^admin$/i);
  const tabs = await A.page.getByRole('tab').allTextContents();
  ok('ADMIN: the console opens with Builds, Users and Integrity',
    ['Builds', 'Users', 'Integrity'].every(t => tabs.some(x => x.includes(t))), tabs.join(' | '));
  await A.page.locator('.admin__table tbody tr').first().waitFor({ timeout: 20_000 });
  await shot(A.page, '01-admin-builds.png');

  const adminToken = await apiLogin('admin', admin);
  const adminCodes = [];
  for (const p of ADMIN_API) adminCodes.push((await api('admin', 'GET', p, adminToken)).status);
  ok('ADMIN: every admin API answers 200', adminCodes.every(c => c === 200), adminCodes.join(','));
  const adminMe = (await api('admin', 'GET', '/auth/me', adminToken)).json;
  const adminKey = (await api('admin', 'GET', '/auth/me/groq-key', adminToken)).json;
  ok('ADMIN: builds on the operator pool, with no personal key and no key shown',
    adminMe?.role === 'admin' && adminKey?.uses_operator_pool === true && adminKey?.last4 == null,
    JSON.stringify(adminKey));
  const adminPut = await api('admin', 'PUT', '/auth/me/groq-key', adminToken, { key: 'gsk_' + 'x'.repeat(48) });
  ok('ADMIN: cannot attach a personal key (400 groq_key_not_needed)',
    adminPut.status === 400 && adminPut.json?.detail === 'groq_key_not_needed', String(adminPut.status));

  // ── The MEMBER: an ordinary user with their own key ─────────────────────────
  const M = await personPage('member');
  await signInUI(M.page, member);
  await M.page.waitForURL(/\/(dashboard|setup-key)/);
  const memberToken = await apiLogin('member', member);
  const memberMe = (await api('member', 'GET', '/auth/me', memberToken)).json;
  const memberKey = (await api('member', 'GET', '/auth/me/groq-key', memberToken)).json;
  ok('MEMBER: role is user', memberMe?.role === 'user', memberMe?.role);
  ok('MEMBER: builds on THEIR OWN key (ready, not the operator pool)',
    memberKey?.ready === true && memberKey?.uses_operator_pool === false && /^.{4}$/.test(memberKey?.last4 ?? ''),
    JSON.stringify({ ready: memberKey?.ready, uses_operator_pool: memberKey?.uses_operator_pool }));
  ok('MEMBER: their key is not one of the operator\'s keys',
    !operatorKeys.some(k => k.slice(-4) === memberKey?.last4), 'compared by last four');
  await M.page.waitForURL(/\/dashboard/, { timeout: 15_000 }).catch(() => {});
  await M.page.waitForTimeout(1200);
  ok('MEMBER: no Admin link in the sidebar', (await M.page.getByRole('link', { name: 'Admin' }).count()) === 0);
  await shot(M.page, '02-member-dashboard.png');
  await M.page.goto(`${BASE}/admin`);
  await screenReady(M.page, /not found/i);
  ok('MEMBER: /admin renders the Not found page (not the console, not a redirect)',
    new URL(M.page.url()).pathname === '/admin' && (await M.page.getByRole('tab', { name: /users/i }).count()) === 0);
  await shot(M.page, '03-member-admin-404.png');
  const memberCodes = [];
  for (const p of ADMIN_API) memberCodes.push((await api('member', 'GET', p, memberToken)).status);
  ok('MEMBER: every admin API is 404', memberCodes.every(c => c === 404), memberCodes.join(','));
  const memberUsersList = await api('member', 'GET', '/admin/users', memberToken);
  ok('MEMBER: cannot list other users or their key state', memberUsersList.status === 404);
  await M.page.goto(`${BASE}/account`);
  await M.page.getByRole('heading', { name: 'Your account' }).waitFor();
  const memberAccount = await M.page.content();
  ok('MEMBER: Account shows their own …last4 and no operator key',
    memberAccount.includes(`…${memberKey?.last4}`) && !operatorKeys.some(k => memberAccount.includes(k.slice(-8))));
  await shot(M.page, '04-member-account.png');

  // ── Back to the ADMIN: what the admin sees of the member's key ──────────────
  const users = (await api('admin', 'GET', '/admin/users', adminToken)).json?.users ?? [];
  const row = users.find(u => u.email === member.email);
  ok('ADMIN: the member\'s row has key STATE and last four only',
    row?.key_state === 'ready' && row?.key_last4 === memberKey?.last4, JSON.stringify({ key_state: row?.key_state, key_last4: row?.key_last4 }));
  // token_version is the session-revocation counter (an integer), not a secret.
  const keyish = users.flatMap(u => Object.keys(u)).filter(k => /key|cipher|secret|token/i.test(k));
  ok('ADMIN: the user list carries no key material field (only key_state / key_last4 / key_verified_at)',
    [...new Set(keyish)].every(k => ['key_state', 'key_last4', 'key_verified_at', 'token_version'].includes(k))
      && users.every(u => !KEY_SHAPE.test(JSON.stringify(u))),
    [...new Set(keyish)].join(','));
  await A.page.getByRole('tab', { name: /users/i }).click();
  const memberRowUI = A.page.locator('tr', { hasText: member.email });
  await memberRowUI.waitFor({ timeout: 15_000 });
  const rowText = await memberRowUI.innerText();
  ok('ADMIN: the Users tab shows the member\'s key as ··last4',
    rowText.includes(`··${memberKey?.last4}`) && !KEY_SHAPE.test(rowText), rowText.replace(/\s+/g, ' ').slice(0, 120));
  await shot(A.page, '05-admin-users.png');
  const tryPaths = [`/admin/users/${row?.id}`, `/admin/users/${row?.id}/groq-key`, `/users/${row?.id}/groq-key`,
    `/auth/users/${row?.id}/groq-key`];
  const tryCodes = [];
  for (const p of tryPaths) tryCodes.push((await api('admin', 'GET', p, adminToken)).status);
  ok('ADMIN: no route returns a user\'s key (guessed paths all 404/405)',
    tryCodes.every(c => c === 404 || c === 405), tryCodes.join(','));
  const openapi = (await api('admin', 'GET', '/openapi.json')).json;
  const keyRoutes = Object.keys(openapi?.paths ?? {}).filter(p => /key/i.test(p));
  ok('the only key routes are the caller\'s own key and the admin\'s pool reset',
    keyRoutes.sort().join(',') === '/admin/reset-keys,/auth/me/groq-key', keyRoutes.join(','));
  const pool = (await api('admin', 'GET', '/admin/health', adminToken)).json;
  const labels = JSON.stringify(pool).match(/"suffix":"[^"]*"/g) ?? [];
  ok('ADMIN: sees the operator pool only as ...last8 labels (admin-only /admin/health)',
    labels.length > 0 && labels.every(l => /"suffix":"\.\.\.[A-Za-z0-9]{8}"|"suffix":"user-key#[0-9a-f]{6}"/.test(l))
      && !KEY_SHAPE.test(JSON.stringify(pool)), `${labels.length} label(s)`);
  const memberReset = await api('member', 'POST', '/admin/reset-keys', memberToken);
  const memberPool = await api('member', 'GET', '/admin/health', memberToken);
  const publicHealth = (await api('member', 'GET', '/health')).json;
  ok('MEMBER: the operator pool is unreachable (reset-keys 404, admin health 404, /health has no keys)',
    memberReset.status === 404 && memberPool.status === 404 && !/suffix|keys/.test(JSON.stringify(publicHealth)),
    `${memberReset.status},${memberPool.status} /health llm=${JSON.stringify(publicHealth?.llm)}`);

  // ── A NEW USER: sign up, the gate, their own key, sign in again ──────────────
  const N = await personPage('fresh');
  await N.page.goto(`${BASE}/register`);
  await screenReady(N.page, /start building/i);
  await N.page.getByLabel('Email', { exact: true }).fill(fresh.email);
  await N.page.getByLabel('Password', { exact: true }).fill(fresh.password);
  await N.page.getByRole('button', { name: /create account/i }).click();
  await N.page.waitForURL(/\/verify\?/);
  let code = null;
  for (let i = 0; i < 30 && !code; i++) { code = latestCode(fresh.email); if (!code) await N.page.waitForTimeout(500); }
  ok('NEW USER: registers and is emailed a 6-digit code', !!code);
  await N.page.getByLabel('Verification code').fill(code ?? '000000');
  await N.page.getByRole('button', { name: /verify/i }).click();
  await N.page.waitForURL(/\/setup-key/);
  await screenReady(N.page, /add your groq key/i);
  ok('NEW USER: lands on the key gate, not the app', true, N.page.url());
  await shot(N.page, '06-new-gate.png');
  const freshToken = await apiLogin('fresh', fresh);
  const noKey = await api('fresh', 'POST', '/projects/', freshToken, { prompt: 'Build a small todo API with SQLite please' });
  ok('NEW USER: with no key, a build is refused (403 groq_key_required): the operator pool is never a fallback',
    noKey.status === 403 && noKey.json?.detail === 'groq_key_required', String(noKey.status));
  const freshKeyBefore = (await api('fresh', 'GET', '/auth/me/groq-key', freshToken)).json;
  ok('NEW USER: is not on the operator pool', freshKeyBefore?.uses_operator_pool === false && !freshKeyBefore?.ready,
    JSON.stringify(freshKeyBefore));
  await N.page.getByLabel('Groq API key').fill(newKey);
  await N.page.getByRole('button', { name: /check and continue/i }).click();
  await N.page.waitForURL(/\/dashboard/, { timeout: 60_000 });
  ok('NEW USER: their key is checked with Groq and opens the app', true, N.page.url());
  await N.page.waitForTimeout(1200);
  ok('NEW USER: no Admin link', (await N.page.getByRole('link', { name: 'Admin' }).count()) === 0);
  await shot(N.page, '07-new-dashboard.png');
  const freshMe = (await api('fresh', 'GET', '/auth/me', freshToken)).json;
  ok('NEW USER: /auth/me shows ready and only the last four', freshMe?.groq_key?.ready === true
    && freshMe?.groq_key?.last4 === newKey.slice(-4) && freshMe?.role === 'user', JSON.stringify(freshMe?.groq_key));
  const freshAdmin = [];
  for (const p of ADMIN_API) freshAdmin.push((await api('fresh', 'GET', p, freshToken)).status);
  ok('NEW USER: every admin API is 404', freshAdmin.every(c => c === 404), freshAdmin.join(','));

  // Sign in again from another device: the key was stored, so no gate this time.
  const N2 = await personPage('fresh');
  await signInUI(N2.page, fresh);
  await N2.page.waitForURL(/\/(dashboard|setup-key)/, { timeout: 20_000 });
  await N2.page.waitForTimeout(1500);
  ok('NEW USER: signing in on a second device goes straight in (key remembered, no gate)',
    /\/dashboard/.test(N2.page.url()), N2.page.url());
  await shot(N2.page, '08-new-second-device.png');

  // The admin's view of the new user: state and last four, nothing more.
  const users2 = (await api('admin', 'GET', '/admin/users', adminToken)).json?.users ?? [];
  const freshRow = users2.find(u => u.email === fresh.email);
  const adminUserData = [JSON.stringify(users2),
    JSON.stringify((await api('admin', 'GET', '/admin/builds', adminToken)).json)];
  ok('ADMIN: the new user\'s key (full or last 8) is in none of the admin\'s user or build data',
    !adminUserData.some(b => b.includes(newKey) || b.includes(newKey.slice(-8))));
  ok('ADMIN: sees the new user with key_state ready and last four only',
    freshRow?.key_state === 'ready' && freshRow?.key_last4 === newKey.slice(-4), JSON.stringify({ key_state: freshRow?.key_state }));
  await N2.ctx.close();
  await N.ctx.close();
  await M.ctx.close();
  await A.ctx.close();
} catch (err) {
  ok('walkthrough ran to the end', false, String(err).slice(0, 300));
}

// Never leave the throwaway account (or its key) behind.
const ft = await apiLogin('fresh', fresh);
if (ft) freshDeleted = (await api('fresh', 'DELETE', '/auth/me', ft, { password: fresh.password })).status < 300;
ok('NEW USER: the throwaway account and its key are deleted', freshDeleted);

// ── Leak scans ────────────────────────────────────────────────────────────────
const newLog = fs.readFileSync(logPath, 'utf8').slice(logSince);
for (const who of ['admin', 'member', 'fresh']) {
  const hit = seen[who].find(b => KEY_SHAPE.test(b));
  ok(`LEAK: no Groq-key-shaped string in any API response ${who} received (${seen[who].length} responses)`,
    !hit, hit ? 'found one (not printed)' : '');
}
ok('LEAK: the operator\'s keys (full or last 8) reach neither user',
  !operatorKeys.some(k => [...seen.member, ...seen.fresh].some(b => b.includes(k) || b.includes(k.slice(-8)))),
  `${operatorKeys.length} operator key(s) checked`);
ok('LEAK: no key (full, last 8 or key-shaped) in this run\'s server log',
  !KEY_SHAPE.test(newLog) && !operatorKeys.some(k => newLog.includes(k.slice(-8))) && !newLog.includes(newKey.slice(-8)));
const unexpected = consoleErrors.filter(e => !/401|403|404|Unauthorized|Not Found|Failed to load resource/i.test(e));
ok('no unexpected console errors', unexpected.length === 0, unexpected.join(' || ').slice(0, 400));

await browser.close();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? '  — ' + d : ''}`);
console.log(`\n${results.filter(r => r[0] === 'PASS').length}/${results.length} passed — screenshots in ${shots}`);
process.exit(results.some(r => r[0] === 'FAIL') ? 1 : 0);
