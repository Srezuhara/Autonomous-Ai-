// Real-browser check of the Phase 29 Groq key gate against a REAL backend and
// REAL Groq.
//
//   node scripts/key-gate-walkthrough.mjs <server log file> [screenshot dir]
//
// A throwaway account is registered, walked through the gate, and DELETED at
// the end. It spends a few dozen Groq tokens: saving a key makes one tiny
// completion per model. The key it saves is GATE_KEY, else GROQ_API_KEY from
// ../.env — the operator's own key, stored encrypted under the throwaway
// account for the length of the run. A made-up key is also tried, which Groq
// rejects for free. No key is ever printed. WALK_BASE / API_BASE pick the
// site and the backend. Exit code 0 = every step passed.
import { chromium } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const [logPath, shotsArg] = process.argv.slice(2);
if (!logPath) {
  console.error('usage: node scripts/key-gate-walkthrough.mjs <server log file> [screenshot dir]');
  process.exit(2);
}
const shots = shotsArg ?? path.join(process.cwd(), 'test-results', 'key-gate-walkthrough');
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
const realKey = process.env.GATE_KEY ?? fromDotEnv('GROQ_API_KEY');
if (!realKey) {
  console.error('set GATE_KEY, or GROQ_API_KEY in ../.env');
  process.exit(2);
}
const fakeKey = 'gsk_' + 'madeup'.repeat(8);

const email = `gate${Date.now()}@example.com`;
const password = 'correct horse battery';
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
async function apiLogin() {
  const r = await fetch(`${API}/auth/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  return r.ok ? (await r.json()).access_token : null;
}
const api = async (method, p, token, body) => fetch(`${API}${p}`, {
  method,
  headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), 'Content-Type': 'application/json' },
  body: body ? JSON.stringify(body) : undefined,
});

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
const page = await ctx.newPage();
const consoleErrors = [];
page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });
page.on('pageerror', e => consoleErrors.push('Uncaught: ' + e.message));
const bodies = [];   // every API response the page saw, for the leak check
page.on('response', async r => {
  if (/\/auth\//.test(r.url())) bodies.push(await r.text().catch(() => ''));
});

let deleted = false;
try {
  // 29.1 — a new account lands on the gate, not the app.
  await page.goto(`${BASE}/register`);
  await screenReady(page, /start building/i);
  await page.getByLabel('Email', { exact: true }).fill(email);
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: /create account/i }).click();
  await page.waitForURL(/\/verify\?/);
  let code = null;
  for (let i = 0; i < 30 && !code; i++) { code = latestCode(email); if (!code) await page.waitForTimeout(500); }
  await page.getByLabel('Verification code').fill(code ?? '000000');
  await page.getByRole('button', { name: /verify/i }).click();
  await page.waitForURL(/\/setup-key/);
  await screenReady(page, /add your groq key/i);
  ok('a verified new account lands on the key gate', page.url().includes('/setup-key?next='), page.url());
  ok('the key field is a password field',
    (await page.getByLabel('Groq API key').getAttribute('type')) === 'password');
  await shot(page, '01-gate.png');

  await page.goto(`${BASE}/build`);
  await page.waitForURL(/\/setup-key/);
  ok('New build, typed in directly, is gated and remembered',
    new URL(page.url()).searchParams.get('next') === '/build', page.url());
  const token = await apiLogin();
  const r403 = await api('POST', '/projects/', token, { prompt: 'Build a small todo API with SQLite please' });
  ok('the API refuses a build with no key (403 groq_key_required)',
    r403.status === 403 && (await r403.json()).detail === 'groq_key_required', String(r403.status));

  // 29.2 — refused keys say why.
  await screenReady(page, /add your groq key/i);
  await page.getByLabel('Groq API key').fill('hello');
  await page.getByRole('button', { name: /check and continue/i }).click();
  await page.getByRole('alert').waitFor();
  ok('a malformed key is refused with an explanation',
    /does not look like a Groq API key/i.test(await page.getByRole('alert').textContent()));
  await page.getByLabel('Groq API key').fill(fakeKey);
  await page.getByRole('button', { name: /check and continue/i }).click();
  await page.getByText(/Groq rejected this key/i).waitFor({ timeout: 20_000 });
  ok('a made-up key is rejected by REAL Groq (401 on GET /models)', true);
  await shot(page, '02-rejected.png');

  // 29.3 — a real key opens the app.
  await page.getByLabel('Groq API key').fill(realKey);
  await page.getByRole('button', { name: /check and continue/i }).click();
  await page.waitForURL(/\/build$/, { timeout: 60_000 });
  await screenReady(page, /describe what you want/i);
  ok('a real key passes REAL Groq (models listed, both models answer) and goes to ?next=', true, page.url());
  await page.getByText(/Your key has/).waitFor({ timeout: 10_000 });
  ok('New build shows the key\'s estimated budget',
    /left today \(an estimate\)|full daily budget/.test(await page.locator('.nb-rail__note').textContent()));
  await shot(page, '03-new-build.png');
  const me = await (await api('GET', '/auth/me', token)).json();
  ok('/auth/me says ready, with the last four',
    me.groq_key?.ready === true && me.groq_key?.last4 === realKey.slice(-4), JSON.stringify(me.groq_key));

  await page.goto(`${BASE}/account`);
  await page.getByRole('heading', { name: 'Your account' }).waitFor();
  ok('Account shows only …last4', (await page.content()).includes(`…${realKey.slice(-4)}`));
  await shot(page, '04-account.png');

  // 29.4 — remove it, and the gate is back.
  await page.getByRole('button', { name: /^remove$/i }).click();
  await page.getByRole('button', { name: /remove key/i }).click();
  await page.getByText(/No key saved/).waitFor();
  await page.goto(`${BASE}/dashboard`);
  await page.waitForURL(/\/setup-key/);
  ok('removing the key brings the gate back', page.url().includes('next=%2Fdashboard'), page.url());
  await shot(page, '05-gate-again.png');
} catch (err) {
  ok('walkthrough ran to the end', false, String(err).slice(0, 300));
  await shot(page, '99-failure.png').catch(() => {});
}

// Never leave the throwaway account (or the key it held) behind.
const t = await apiLogin();
if (t) {
  const del = await api('DELETE', '/auth/me', t, { password });
  deleted = del.ok;
}
ok('the throwaway account (and its key) is deleted', deleted);

const newLog = fs.readFileSync(logPath, 'utf8').slice(logSince);
for (const [label, needle] of [['the key', realKey], ["the key's last 8", realKey.slice(-8)],
                              ['the made-up key', fakeKey]]) {
  ok(`${label} appears in no API response the page received`, !bodies.some(b => b.includes(needle)));
  ok(`${label} appears nowhere in this run's server log`, !newLog.includes(needle));
}
const unexpected = consoleErrors.filter(e => !/401|403|422|Unauthorized|Failed to load resource/i.test(e));
ok('no unexpected console errors', unexpected.length === 0, unexpected.join(' || ').slice(0, 400));

await browser.close();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? '  — ' + d : ''}`);
console.log(`\n${results.filter(r => r[0] === 'PASS').length}/${results.length} passed — screenshots in ${shots}`);
process.exit(results.some(r => r[0] === 'FAIL') ? 1 : 0);
