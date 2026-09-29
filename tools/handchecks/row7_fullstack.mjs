/**
 * Hand-check of row 7 (React + FastAPI task board) — use the page like a person.
 *
 * Run from anywhere; Playwright is resolved from the repo's `frontend/`:
 *   node tools/handchecks/row7_fullstack.mjs <project-dir>
 *
 * <project-dir> must already have a built `frontend/dist`, and it should be a
 * SCRATCH COPY: the backend writes its SQLite file inside the project, and a
 * fresh database is what makes "No tasks yet" checkable. Delete the copy's
 * database first.
 *
 * The first row 7 hand-check (2026-09-20) started the backend, POSTed a task
 * and fetched the page for a 200. Nothing in it ever pressed a button, so a
 * page whose "Done" button 422s would have passed it: counting is not
 * checking. This one drives the prompt's four actions through the UI (list,
 * add through the form, mark done, delete) and checks each against the
 * backend's own answer, plus the empty state and a reload.
 *
 * It reads any build of the row: controls are found by role and text, and the
 * completion field may be called `done` or `completed`.
 */
import { createServer, request as httpRequest } from 'node:http';
import { readFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { spawn } from 'node:child_process';
import { extname, join, normalize } from 'node:path';
import { createServer as netServer } from 'node:net';

const require = createRequire('C:/programes/comppython/Aiautonomous/frontend/package.json');
const { chromium } = require('playwright');

const PROJECT = process.argv[2];
if (!PROJECT) { console.log('  usage: row7_fullstack.mjs <scratch copy of the build>'); process.exit(2); }
const DIST = join(PROJECT, 'frontend', 'dist');
if (!existsSync(join(DIST, 'index.html'))) { console.log(`  no built page at ${DIST}`); process.exit(2); }
const PYTHON = 'C:/programes/comppython/Aiautonomous/venv/Scripts/python.exe';

const results = [];
const check = (name, ok, detail = '') => {
  results.push({ ok, name });
  console.log(`  [${ok ? 'PASS' : 'FAIL'}]  ${name}${detail ? `  ${detail}` : ''}`);
};
// From the OS: a fixed port once let a leftover server answer for the wrong build.
const freePort = () => new Promise((r) => {
  const s = netServer().listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => r(p)); });
});
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const done = (t) => Boolean(t && (t.done ?? t.completed ?? t.is_done ?? t.complete));

// ── the backend, the way the build's README starts it ───────────────────────
const API_PORT = await freePort();
const backend = spawn(PYTHON, ['-m', 'uvicorn', 'backend.main:app', '--host', '127.0.0.1',
  '--port', String(API_PORT)], { cwd: PROJECT, env: { ...process.env, PYTHONUTF8: '1' } });
let backendLog = '';
backend.stdout.on('data', (d) => { backendLog += d; });
backend.stderr.on('data', (d) => { backendLog += d; });
const api = async (path, init) => {
  const r = await fetch(`http://127.0.0.1:${API_PORT}${path}`, init);
  return { status: r.status, body: r.status === 204 ? null : await r.json().catch(() => null) };
};

// ── the built page, with /api proxied to the backend (what `vite` does in dev) ─
const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
  '.svg': 'image/svg+xml', '.json': 'application/json', '.ico': 'image/x-icon' };
const web = createServer(async (req, res) => {
  if ((req.url || '').startsWith('/api')) {
    const up = httpRequest({ host: '127.0.0.1', port: API_PORT, path: req.url, method: req.method,
      headers: req.headers }, (r) => { res.writeHead(r.statusCode, r.headers); r.pipe(res); });
    up.on('error', () => res.writeHead(502).end('backend unreachable'));
    req.pipe(up);
    return;
  }
  const path = (req.url || '/').split('?')[0];
  const file = join(DIST, normalize(path === '/' ? '/index.html' : path));
  try {
    const body = await readFile(file);
    res.writeHead(200, { 'Content-Type': TYPES[extname(file)] || 'application/octet-stream' });
    res.end(body);
  } catch { res.writeHead(404).end('not found'); }
});
await new Promise((r) => web.listen(0, '127.0.0.1', r));
const WEB = `http://127.0.0.1:${web.address().port}`;

const browser = await chromium.launch();
const page = await browser.newPage();
const consoleErrors = [];
const pageErrors = [];
const failedCalls = [];
page.on('console', (m) => m.type() === 'error' && consoleErrors.push(m.text()));
page.on('pageerror', (e) => pageErrors.push(String(e)));
page.on('response', (r) => r.url().includes('/api') && r.status() >= 400 &&
  failedCalls.push(`${r.request().method()} ${new URL(r.url()).pathname} -> ${r.status()}`));

const TITLE = `Row 7 hand check ${Date.now() % 100000}`;
// A task's row is the innermost element holding both its title and a button,
// whatever the tag: the first version asked for `li, tr, [class*=task]`, and
// the known-good control renders `<div className="row">` — the instrument
// timed out on a working page ([[a-checker-is-a-hypothesis]]).
//
// And the title must be an element's WHOLE text. Against `1b0561ac` the title
// was "on the page" only inside a 422 error message that quoted the request
// body, and the check passed "adding shows it on the page" on a board that
// never lists anything; the clicks that followed hit the form's own button.
const shown = () => page.getByText(TITLE, { exact: true });
const row = () => page.locator('*').filter({ has: shown() })
  .filter({ has: page.locator('button, input[type="checkbox"]') }).last();
// A control that is not there is a FAIL with a reason, not a crash of the check.
const press = async (loc, what) => {
  try { await loc.click({ timeout: 5000 }); return ''; } catch (e) {
    return `could not press ${what}: ${String(e.message).split('\n')[0]}`;
  }
};

try {
  let listed = null;
  for (let i = 0; i < 40 && listed === null; i++) {
    try { listed = await api('/api/tasks'); } catch { await sleep(500); }
  }
  check('the backend starts the way its README says', listed?.status === 200,
    listed ? String(listed.status) : backendLog.slice(-400));
  check('...on a fresh database (no tasks)', Array.isArray(listed?.body) && listed.body.length === 0,
    JSON.stringify(listed?.body)?.slice(0, 120));

  const resp = await page.goto(WEB, { waitUntil: 'networkidle' });
  check('the built page is served', resp?.status() === 200, String(resp?.status()));
  const rootHtml = await page.locator('#root').innerHTML().catch(() => '');
  check('...and React mounted something into #root', rootHtml.trim().length > 0, `${rootHtml.length} chars`);
  check("the empty board says 'No tasks yet'", await page.getByText(/no tasks yet/i).count() > 0);

  // ADD, through the form.
  const input = page.locator('form input[type="text"], form input:not([type]), input[type="text"]').first();
  await input.fill(TITLE);
  const submit = page.locator('form button[type="submit"], form button').first();
  const missedAdd = await press(submit, "the form's submit button");
  if (missedAdd) console.log(`  (${missedAdd})`);
  await shown().first().waitFor({ timeout: 5000 }).catch(() => {});
  check('adding a task through the form shows it on the page', await row().count() > 0);
  const afterAdd = (await api('/api/tasks')).body || [];
  const task = afterAdd.find((t) => t.title === TITLE);
  check('...and the backend stored it', Boolean(task), JSON.stringify(afterAdd).slice(0, 160));
  check('...not done yet', task && !done(task), JSON.stringify(task));

  // MARK DONE, through the task's own control.
  const toggle = row().locator('button, input[type="checkbox"]')
    .filter({ hasNotText: /delete|remove/i }).first();
  const before = failedCalls.length;
  const missed = await press(toggle, "the task's done control");
  await sleep(1200);
  const afterDone = ((await api('/api/tasks')).body || []).find((t) => t.title === TITLE);
  check('marking it done is stored by the backend', !missed && done(afterDone),
    `${missed || JSON.stringify(afterDone)}${failedCalls.length > before ? `; ${failedCalls.slice(before).join(', ')}` : ''}`);
  // Not a BUTTON styled `.error`: `7162cc4d`'s Delete button is, and this read
  // its label as an error message on a page showing none.
  const errorText = await page.locator('.error:not(button), [role="alert"]').allInnerTexts();
  check('...and the page shows no error for it', errorText.join('').trim() === '', errorText.join(' | ').slice(0, 200));

  // RELOAD: the board is the backend's, not the page's memory.
  await page.reload({ waitUntil: 'networkidle' });
  check('after a reload the task is still listed', await row().count() > 0);

  // DELETE, through the task's own control: the innermost element holding the
  // title AND a delete button. `row()` may stop at a box holding only the
  // title and the checkbox (`7162cc4d` puts Delete beside that box).
  const DEL = /delete|remove|✕|×|🗑/i;
  const del = page.locator('*').filter({ has: shown() })
    .filter({ has: page.locator('button').filter({ hasText: DEL }) }).last()
    .locator('button').filter({ hasText: DEL }).first();
  const missedDel = await press(del, "the task's delete control");
  await sleep(1200);
  const afterDel = (await api('/api/tasks')).body || [];
  check('deleting it removes it from the backend',
    !missedDel && !afterDel.some((t) => t.title === TITLE),
    missedDel || JSON.stringify(afterDel).slice(0, 160));
  check('...and from the page', await shown().count() === 0);
  check("...and the empty board says 'No tasks yet' again", await page.getByText(/no tasks yet/i).count() > 0);

  check('no /api call failed while using the page', failedCalls.length === 0, failedCalls.join(', '));
  check('no uncaught page error', pageErrors.length === 0, pageErrors.join(' | ').slice(0, 300));
  check('no console error', consoleErrors.length === 0, consoleErrors.join(' | ').slice(0, 300));
} finally {
  await browser.close();
  web.close();
  backend.kill();
}
check('the backend logged no traceback', !backendLog.includes('Traceback'), backendLog.slice(-300));
const bad = results.filter((r) => !r.ok);
console.log(`\n${results.length - bad.length}/${results.length} hand-checks passed`);
process.exit(bad.length ? 1 : 0);
