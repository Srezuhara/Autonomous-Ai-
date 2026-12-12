// Real-browser walkthrough of the account flow (Phase 28) against a REAL backend.
//
//   node scripts/auth-walkthrough.mjs <server log file> [screenshot dir]
//
// The server must run with EMAIL_BACKEND=console and --log-file <server log
// file>: the verification code is read from that log, exactly as a developer
// would read it. WALK_BASE picks the site (default: the Vite dev server).
//
//   WALK_BASE=http://localhost:5173   (npm run dev, proxying to :8000)
//   WALK_BASE=http://localhost:8000   (the built SPA served by the backend)
//
// Every run registers a fresh throwaway account and DELETES it at the end,
// so it is safe against the real database. It spends no Groq tokens.
// Exit code 0 = every step passed.
import { chromium } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const [logPath, shotsArg] = process.argv.slice(2);
if (!logPath) {
  console.error('usage: node scripts/auth-walkthrough.mjs <server log file> [screenshot dir]');
  process.exit(2);
}
const shots = shotsArg ?? path.join(process.cwd(), 'test-results', 'auth-walkthrough');
fs.mkdirSync(shots, { recursive: true });

const BASE = process.env.WALK_BASE ?? 'http://localhost:5173';
const email = `walk${Date.now()}@example.com`;
const password = 'correct horse battery';
const results = [];
const ok = (name, cond, detail = '') => results.push([cond ? 'PASS' : 'FAIL', name, detail]);
const shot = (page, name) => page.screenshot({ path: path.join(shots, name) });
// Routes animate out and then in, so the URL changes before the new screen
// exists. Interacting on the URL alone typed into the OUTGOING page's fields.
const screenReady = (page, heading) => page.getByRole('heading', { name: heading }).waitFor();

function latestCode() {
  const log = fs.readFileSync(logPath, 'utf8');
  const blocks = log.split('[EMAIL_BACKEND=console').filter(b => b.includes(email));
  const m = blocks.length ? blocks[blocks.length - 1].match(/\b(\d{6})\b/) : null;
  return m ? m[1] : null;
}

async function waitForCode(page) {
  let code = null;
  for (let i = 0; i < 30 && !code; i++) {
    code = latestCode();
    if (!code) await page.waitForTimeout(500);
  }
  return code;
}

const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 860 } });
const consoleErrors = [];
page.on('console', m => { if (m.type() === 'error') consoleErrors.push(m.text()); });
page.on('pageerror', e => consoleErrors.push('Uncaught: ' + e.message));

try {
  // 1. A protected page sends an anonymous visitor to sign in, remembering where.
  await page.goto(`${BASE}/dashboard`);
  await page.waitForURL(/\/login\?next=/);
  await screenReady(page, /welcome back/i);
  ok('anonymous /dashboard → /login?next=%2Fdashboard', page.url().endsWith('/login?next=%2Fdashboard'), page.url());
  await shot(page, '01-login.png');

  // 2. The public landing page shows nobody's builds and no key data.
  await page.goto(`${BASE}/`);
  await page.waitForTimeout(1500);
  ok('anonymous landing: no builds feed', (await page.locator('#builds').count()) === 0);
  ok('anonymous landing: no key pool', !(await page.content()).includes('keys in rotation'));

  // 3. Register → the code screen.
  await page.goto(`${BASE}/register`);
  await page.getByLabel('Email', { exact: true }).fill(email);
  await page.getByLabel('Password', { exact: true }).fill(password);
  await shot(page, '02-register.png');
  await page.getByRole('button', { name: /create account/i }).click();
  await page.waitForURL(/\/verify\?/);
  await screenReady(page, /check your/i);
  ok('register → /verify', page.url().includes('/verify?email='), page.url());

  // 4. The emailed code verifies and signs in.
  const code = await waitForCode(page);
  ok('a 6-digit code was emailed (server log)', !!code, `no code for ${email} in ${logPath}`);
  await page.getByLabel('Verification code').fill(code ?? '000000');
  await shot(page, '03-verify.png');
  await page.getByRole('button', { name: /verify/i }).click();
  await page.waitForURL(/\/dashboard/);
  ok('verify → dashboard', page.url().endsWith('/dashboard'));
  await page.waitForTimeout(1200);
  await shot(page, '04-dashboard.png');

  // 5. A hard reload keeps the session (refresh cookie → new access token).
  // Since Phase 29 a new account has no Groq key yet, so the app sends it on
  // to /setup-key; that page is behind sign-in too. Signed out means /login.
  const signedInPage = url => /\/(dashboard|setup-key)(\?|$)/.test(new URL(url).pathname + new URL(url).search);
  await page.reload();
  await page.waitForTimeout(1500);
  ok('reload keeps you signed in', signedInPage(page.url()) && !/\/login/.test(page.url()), page.url());

  // 6. Account page, then sign out everywhere.
  await page.goto(`${BASE}/account`);
  await page.getByRole('heading', { name: 'Your account' }).waitFor();
  ok('account page shows your email', (await page.content()).includes(email));
  await shot(page, '05-account.png');
  await page.getByRole('button', { name: /sign out everywhere/i }).click();
  await page.waitForURL(/\/login/);
  await screenReady(page, /welcome back/i);
  ok('sign out → /login', page.url().includes('/login'));
  await page.goto(`${BASE}/dashboard`);
  await page.waitForURL(/\/login/);
  ok('after sign-out the app is closed again', page.url().includes('/login'));

  // 7. Wrong password, then the right one.
  await page.getByLabel('Email', { exact: true }).fill(email);
  await page.getByLabel('Password', { exact: true }).fill('wrong password');
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.getByRole('alert').waitFor();
  ok('wrong password → clear error', (await page.getByRole('alert').textContent()).includes('do not match'));
  await shot(page, '06-login-error.png');
  await page.getByLabel('Password', { exact: true }).fill(password);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.waitForURL(/\/dashboard/);
  ok('right password → dashboard', page.url().endsWith('/dashboard'));

  // 8. Forgot / reset password with the emailed code.
  await page.goto(`${BASE}/account`);
  await page.getByRole('button', { name: /sign out everywhere/i }).click();
  await page.waitForURL(/\/login/);
  await page.goto(`${BASE}/forgot-password?email=${encodeURIComponent(email)}`);
  await page.getByRole('button', { name: /send reset code/i }).click();
  await page.waitForURL(/\/reset-password/);
  await screenReady(page, /choose a new/i);
  await page.waitForTimeout(700);
  const resetCode = await waitForCode(page);
  ok('a reset code was emailed', !!resetCode && resetCode !== code, String(resetCode));
  const newPassword = 'a brand new passphrase';
  await page.getByLabel('Reset code').fill(resetCode ?? '000000');
  await page.getByLabel('New password').fill(newPassword);
  await page.getByRole('button', { name: /set new password/i }).click();
  await page.waitForURL(/\/login\?reset=1/);
  await screenReady(page, /welcome back/i);
  ok('reset → sign-in screen with confirmation', (await page.content()).includes('password has been reset'));
  await page.getByLabel('Password', { exact: true }).fill(newPassword);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.waitForURL(/\/dashboard/);
  ok('the new password signs in', page.url().endsWith('/dashboard'));

  // 9. Phone width.
  const phone = await browser.newPage({ viewport: { width: 390, height: 800 } });
  await phone.goto(`${BASE}/login`);
  await phone.waitForTimeout(800);
  const overflow = await phone.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  ok('login fits a 390px phone', overflow <= 0, `overflow=${overflow}px`);
  await shot(phone, '07-login-phone.png');
  await phone.close();

  // 10. Delete the throwaway account — which also proves deletion works.
  await page.goto(`${BASE}/account`);
  await page.getByRole('button', { name: /delete my account/i }).click();
  await page.getByLabel('Confirm with your password').fill(newPassword);
  await page.getByRole('button', { name: /delete account and all builds/i }).click();
  await page.waitForURL(/\/login\?deleted=1/);
  await screenReady(page, /welcome back/i);
  ok('account deleted → sign-in with notice', page.url().includes('deleted=1'));
  await page.getByLabel('Email', { exact: true }).fill(email);
  await page.getByLabel('Password', { exact: true }).fill(newPassword);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.getByRole('alert').waitFor();
  ok('a deleted account cannot sign in', (await page.getByRole('alert').textContent()).includes('do not match'));
} catch (err) {
  ok('walkthrough ran to the end', false, String(err).slice(0, 300));
  await shot(page, '99-failure.png').catch(() => {});
}

// 401s are expected: the app probes the session before anyone signs in.
const unexpected = consoleErrors.filter(e => !/401|Unauthorized|Failed to load resource/.test(e));
ok('no unexpected console errors', unexpected.length === 0, unexpected.join(' || ').slice(0, 400));

await browser.close();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${s === 'FAIL' && d ? '  — ' + d : ''}`);
console.log(`\n${results.filter(r => r[0] === 'PASS').length}/${results.length} passed — screenshots in ${shots}`);
process.exit(results.some(r => r[0] === 'FAIL') ? 1 : 0);
