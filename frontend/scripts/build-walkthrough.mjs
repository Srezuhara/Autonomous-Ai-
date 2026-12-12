// One real build through the browser, with the Docker sandbox at work —
// Part 3 of docs/BROWSER_E2E_CHECKLIST.md, automated.
//
//   node scripts/build-walkthrough.mjs [screenshot dir]
//
// SPENDS GROQ TOKENS: run `run_live_matrix.py --dry-run --rows 1` first.
// Needs an admin account: ADMIN_EMAIL / ADMIN_PASSWORD, or MATRIX_EMAIL /
// MATRIX_PASSWORD (environment or ../.env), a running backend on the Docker
// sandbox, and `docker` on PATH. The build it creates is DELETED at the end
// (3.6 is the proof that deletion removes its environment volume).
// WALK_BASE / API_BASE pick the site and the backend; WALK_HEADED=1 shows the
// browser. Exit code 0 = every step passed.
import { chromium } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const shots = process.argv[2] ?? path.join(process.cwd(), 'test-results', 'build-walkthrough');
fs.mkdirSync(shots, { recursive: true });

const BASE = process.env.WALK_BASE ?? 'http://localhost:5173';
const API = process.env.API_BASE ?? 'http://localhost:8000';
const PROMPT = 'A simple FastAPI task manager with SQLite. One Task entity: id, title, done, '
  + 'created_at. CRUD endpoints to create, list, get, update and delete a task.';
const BUILD_TIMEOUT_MS = 45 * 60_000;
const TERMINAL = ['done', 'done_with_context', 'unusable', 'failed', 'cancelled'];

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

const results = [];
const ok = (name, cond, detail = '') => results.push([cond ? 'PASS' : 'FAIL', name, detail]);
const log = msg => console.log(`[${new Date().toLocaleTimeString()}] ${msg}`);
const shot = (page, name) => page.screenshot({ path: path.join(shots, name) });
const screenReady = (page, heading) => page.getByRole('heading', { name: heading }).first().waitFor();

// BUILD_REPORT.md carries emoji; Windows' default console codepage cannot print
// them, and the helper died there before 3.5/3.6 could run (2026-12-12).
const PY_OPTS = { encoding: 'utf8', env: { ...process.env, PYTHONIOENCODING: 'utf-8' } };
const docker = (...args) => execFileSync('docker', args, { encoding: 'utf8' }).split(/\r?\n/).filter(Boolean);
const sandboxContainers = () => docker('ps', '--filter', 'label=aiautonomous.sandbox=1', '--format', '{{.Names}}');
const envVolumes = () => docker('volume', 'ls', '--filter', 'label=aiautonomous.env=1', '--format', '{{.Name}}');

async function apiLogin() {
  const r = await fetch(`${API}/auth/login`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email: adminEmail, password: adminPassword }),
  });
  return r.ok ? (await r.json()).access_token : null;
}
// The access token lives 15 minutes and a build can outlive it: log in again
// every 10 minutes rather than on every poll.
let token = null;
let tokenAt = 0;
async function apiGet(p) {
  if (!token || Date.now() - tokenAt > 10 * 60_000) { token = await apiLogin(); tokenAt = Date.now(); }
  return fetch(`${API}${p}`, { headers: { Authorization: `Bearer ${token}` } });
}

const volumesBefore = new Set(envVolumes());
const browser = await chromium.launch({ headless: !process.env.WALK_HEADED });
const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 }, acceptDownloads: true });
const page = await ctx.newPage();
const consoleErrors = [];
const wsWarnings = [];   // useBuildProgress warns "[WS] …" when it gives up on the socket
page.on('console', m => {
  if (m.type() === 'error') consoleErrors.push(m.text());
  if (m.type() === 'warning' && m.text().startsWith('[WS]')) wsWarnings.push(m.text());
});
page.on('pageerror', e => consoleErrors.push('Uncaught: ' + e.message));

// 3.2 — the handshake as the browser sent it. Playwright's own websocket event
// has the URL but not the headers; the DevTools protocol has both.
const handshakes = new Map();
const cdp = await ctx.newCDPSession(page);
await cdp.send('Network.enable');
cdp.on('Network.webSocketCreated', e => handshakes.set(e.requestId, { url: e.url }));
cdp.on('Network.webSocketWillSendHandshakeRequest', e =>
  Object.assign(handshakes.get(e.requestId) ?? {}, { reqHeaders: e.request.headers }));
cdp.on('Network.webSocketHandshakeResponseReceived', e =>
  Object.assign(handshakes.get(e.requestId) ?? {}, { status: e.response.status }));

let buildId = null;
let buildDeleted = false;
try {
  await page.goto(`${BASE}/build`);
  await page.waitForURL(/\/login/);
  await screenReady(page, /welcome back/i);
  await page.getByLabel('Email', { exact: true }).fill(adminEmail);
  await page.getByLabel('Password', { exact: true }).fill(adminPassword);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.waitForURL(/\/build$/);
  await screenReady(page, /describe what you want/i);

  // 3.1 — New build, as a person would: type the prompt, press Build app.
  await page.locator('#build-prompt-input').fill(PROMPT);
  await shot(page, '01-new-build.png');
  await page.locator('#start-build-btn').click();
  await page.waitForURL(/\/build\/[0-9a-f-]{8,}/);
  buildId = page.url().split('/build/')[1];
  log(`build ${buildId} started`);
  await screenReady(page, /building your app/i);
  ok('3.1 New build opens the build page', true, buildId);

  // Watch the build: the steps the page shows, the sandbox containers, the status.
  const seenContainers = new Set();
  const stepsSeen = new Set();
  const began = Date.now();
  let status = null;
  let lastStep = null;
  while (Date.now() - began < BUILD_TIMEOUT_MS) {
    for (const c of sandboxContainers()) {
      if (!seenContainers.has(c)) log(`  container up: ${c}`);
      seenContainers.add(c);
    }
    const sub = await page.locator('.page-head__sub').first().textContent().catch(() => '');
    const m = sub?.match(/Step (\d+) of/);
    if (m) stepsSeen.add(Number(m[1]));
    if (m && m[1] !== lastStep) {
      lastStep = m[1];
      log(`  page shows: ${sub.trim()}`);
      await shot(page, `02-build-step-${m[1]}.png`);
    }
    const s = await (await apiGet(`/jobs/${buildId}/status`)).json().catch(() => null);
    status = (s?.status ?? '').toLowerCase();
    if (TERMINAL.includes(status)) break;
    await page.waitForTimeout(1500);
  }
  log(`build finished: ${status} after ${Math.round((Date.now() - began) / 1000)} s`);
  ok('3.1 the steps advance live on the page', stepsSeen.size >= 3,
    `steps seen: ${[...stepsSeen].sort((a, b) => a - b).join(',')}`);

  // Every socket, not the first: React StrictMode mounts the page twice in
  // development, and the first socket is closed before its handshake answers.
  const sockets = [...handshakes.values()].filter(h => h.url?.includes(`/ws/jobs/${buildId}`));
  const ws = sockets.find(h => h.status === 101) ?? sockets[0];
  const proto = ws?.reqHeaders?.['Sec-WebSocket-Protocol'] ?? ws?.reqHeaders?.['sec-websocket-protocol'] ?? '';
  ok('3.2 /ws/jobs/<id> upgrades with 101', ws?.status === 101,
    `${sockets.length} socket(s), statuses: ${sockets.map(s => s.status ?? 'none').join(',')}`);
  ok('3.2 the page never fell back to REST polling', !wsWarnings.length, wsWarnings.join(' || ').slice(0, 200));
  ok('3.2 the token travels as Sec-WebSocket-Protocol: bearer, eyJ…', /^bearer,\s*eyJ/.test(proto), proto.slice(0, 20) + '…');
  ok('3.2 the token is not in the WebSocket URL', !!ws && !/token|eyJ/.test(ws.url), ws?.url);

  const stillUp = sandboxContainers();
  ok('3.3 short-lived aia-sbx-… containers appeared during the build',
    [...seenContainers].some(c => c.startsWith('aia-sbx-')), [...seenContainers].slice(0, 4).join(', '));
  ok('3.3 …and are gone afterwards', stillUp.length === 0, stillUp.join(', '));

  const newVolumes = envVolumes().filter(v => !volumesBefore.has(v));
  ok('3.4 a new aia-env-<app>-<hash> volume for this build', newVolumes.some(v => v.startsWith('aia-env-')),
    newVolumes.join(', '));

  // 3.5 — the verdict, the report and the ZIP.
  ok('3.5 the build finished downloadable (done / done_with_context)',
    ['done', 'done_with_context'].includes(status), status);
  let record = null;
  for (let i = 0; i < 20; i++) {   // the record lands after manual routing
    record = await (await apiGet(`/jobs/${buildId}/status`)).json();
    if ((record.verification ?? []).length) break;
    await page.waitForTimeout(3000);
  }
  const smoke = (record.verification ?? []).find(v => v.check === 'runtime_smoke');
  log(`verification: ${JSON.stringify(record.verification ?? []).slice(0, 600)}`);
  log(`smoke_summary: ${record.smoke_summary ?? ''}`);

  await page.goto(`${BASE}/projects/${buildId}`);
  await page.locator('#download-zip-btn').waitFor({ timeout: 30_000 });
  await page.waitForTimeout(1200);
  await shot(page, '03-report.png');
  const dl = page.waitForEvent('download');
  await page.locator('#download-zip-btn').click();
  const file = await dl;
  const saved = path.join(shots, 'build.zip');
  await file.saveAs(saved);
  const names = execFileSync('../venv/Scripts/python.exe', ['-c',
    'import sys, zipfile; print("\\n".join(zipfile.ZipFile(sys.argv[1]).namelist()))', saved],
    PY_OPTS).split(/\r?\n/).filter(Boolean);
  const reportName = names.find(n => n.endsWith('BUILD_REPORT.md'));
  ok('3.5 the ZIP contains BUILD_REPORT.md', !!reportName, `${names.length} files`);
  const report = reportName ? execFileSync('../venv/Scripts/python.exe', ['-c',
    'import sys, zipfile; print(zipfile.ZipFile(sys.argv[1]).read(sys.argv[2]).decode())', saved, reportName],
    PY_OPTS) : '';
  fs.writeFileSync(path.join(shots, 'BUILD_REPORT.md'), report);
  const smokeLine = report.split(/\r?\n/).find(l => l.includes('`runtime_smoke`')) ?? '';
  ok('3.5 the runtime smoke probed routes (report)', /probed|route/i.test(smokeLine) && !/did not apply/i.test(smokeLine),
    smokeLine.trim().slice(0, 160));
  ok('3.5 the runtime smoke is in the verification record', !!smoke, JSON.stringify(smoke ?? {}).slice(0, 160));

  // 3.6 — delete it from its page; its environment volume goes with it.
  page.once('dialog', d => d.accept());
  await page.getByRole('button', { name: 'Delete project' }).click();
  await page.waitForURL(/\/dashboard$/);
  buildDeleted = true;
  ok('3.6 Delete project → back on the dashboard', true);
  let left = newVolumes;
  for (let i = 0; i < 10 && left.length; i++) {
    await page.waitForTimeout(1000);
    const now = new Set(envVolumes());
    left = newVolumes.filter(v => now.has(v));
  }
  ok('3.6 the build\'s aia-env-… volume is gone', newVolumes.length > 0 && left.length === 0,
    left.length ? `still there: ${left.join(', ')}` : newVolumes.join(', '));
  const gone = await apiGet(`/projects/${buildId}`);
  ok('3.6 the build is gone from the API (404)', gone.status === 404, String(gone.status));
} catch (err) {
  ok('walkthrough ran to the end', false, String(err).slice(0, 300));
  await shot(page, '99-failure.png').catch(() => {});
}

if (buildId && !buildDeleted) log(`NOTE: build ${buildId} was NOT deleted — inspect it, then delete it from its page`);
const unexpected = consoleErrors.filter(e => !/401|Unauthorized|Failed to load resource/i.test(e));
ok('no unexpected console errors', unexpected.length === 0, unexpected.join(' || ').slice(0, 400));

await browser.close();
for (const [s, n, d] of results) console.log(`[${s}] ${n}${d ? '  — ' + d : ''}`);
console.log(`\n${results.filter(r => r[0] === 'PASS').length}/${results.length} passed — screenshots in ${shots}`);
process.exit(results.some(r => r[0] === 'FAIL') ? 1 : 0);
