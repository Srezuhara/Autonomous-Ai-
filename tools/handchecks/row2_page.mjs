/**
 * Hand-check of row 2's PAGE (FastAPI + plain HTML/JS bookmark manager) —
 * use it like a person: open it, add a bookmark through the form, filter by tag.
 *
 *   node tools/handchecks/row2_page.mjs <scratch copy of the build>
 *
 * Pass a SCRATCH COPY: its SQLite files are deleted first, so the run starts
 * from the state a user who just unzipped it would have.
 *
 * `row2_bookmarks.py` asks the API; its page section only READS markup. That
 * is the kind of check that passed row 7's `1b0561ac`, a board that never
 * listed a task, because nothing ever pressed a button (2026-09-27). This one
 * drives the three things the prompt asks of the frontend — list, add through
 * a form, filter by tag — and checks each against the backend's own answer.
 *
 * The page is loaded from the origin its README gives (http://localhost:8000
 * unless the page names another), and Playwright routes that origin to the
 * build's backend on a free port. The browser therefore sees one origin, as a
 * user does, while our platform server keeps port 8000. A page the app does
 * not serve is a FAIL, and is then served from disk so the rest can still be
 * judged.
 *
 * It reads any build of the row: routes come from /openapi.json, the form's
 * fields are found by name/id/placeholder/label, the tag control by type.
 * A title counts as shown only when it is an element's WHOLE text — a title
 * inside an error message that quotes the request is not a listed bookmark.
 */
import { spawn } from 'node:child_process';
import { readFileSync, readdirSync, statSync, unlinkSync, existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { basename, extname, join } from 'node:path';
import { createServer as netServer } from 'node:net';

const require = createRequire('C:/programes/comppython/Aiautonomous/frontend/package.json');
const { chromium } = require('playwright');

const PROJECT = process.argv[2];
if (!PROJECT || !existsSync(PROJECT)) {
  console.log('  usage: row2_page.mjs <scratch copy of the build>'); process.exit(2);
}
const PYTHON = 'C:/programes/comppython/Aiautonomous/venv/Scripts/python.exe';

const results = [];
const check = (name, ok, detail = '') => {
  results.push({ ok, name, detail });
  console.log(`  [${ok ? 'PASS' : 'FAIL'}]  ${name}${detail ? `  ${detail}` : ''}`);
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const freePort = () => new Promise((r) => {
  const s = netServer().listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => r(p)); });
});

// ── the project's files ──────────────────────────────────────────────────────
const SKIP = new Set(['node_modules', '__pycache__', '.pytest_cache', '.git', 'venv', '.venv', 'tests']);
const walk = (dir) => readdirSync(dir).flatMap((n) => {
  const p = join(dir, n);
  if (SKIP.has(n)) return [];
  return statSync(p).isDirectory() ? walk(p) : [p];
});
const files = walk(PROJECT);
for (const f of files) {
  if (/\.(db|sqlite3?)$/i.test(f)) { try { unlinkSync(f); } catch { /* held open */ } }
}
const htmlFiles = files.filter((f) => extname(f) === '.html');
const source = files.filter((f) => /\.(html|js)$/.test(f))
  .map((f) => readFileSync(f, 'utf8')).join('\n');

// The origin(s) the page's scripts call. A user following the README runs the
// backend there, so the browser is put there too.
const origins = [...new Set((source.match(/https?:\/\/(?:localhost|127\.0\.0\.1)(?::\d+)?/g) || []))];
const ORIGIN = origins.find((o) => o.includes('localhost')) || origins[0] || 'http://localhost:8000';
const intercepted = [...new Set([ORIGIN, ...origins])];

// ── the backend, the way the README starts it ────────────────────────────────
const entry = [['backend/main.py', 'backend.main:app'], ['main.py', 'main:app'],
  ['app/main.py', 'app.main:app'], ['backend/app.py', 'backend.app:app'], ['api/main.py', 'api.main:app']]
  .find(([f]) => existsSync(join(PROJECT, f)))?.[1] || 'main:app';
const PORT = await freePort();
const BACKEND = `http://127.0.0.1:${PORT}`;
const backend = spawn(PYTHON, ['-m', 'uvicorn', entry, '--host', '127.0.0.1', '--port', String(PORT)],
  { cwd: PROJECT, env: { ...process.env, PYTHONUTF8: '1', PYTHONPATH: PROJECT } });
let backendLog = '';
backend.stdout.on('data', (d) => { backendLog += d; });
backend.stderr.on('data', (d) => { backendLog += d; });

const api = async (method, path, body) => {
  try {
    const r = await fetch(BACKEND + path, { method, redirect: 'follow',
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined });
    const text = await r.text();
    let parsed = text;
    try { parsed = text ? JSON.parse(text) : null; } catch { /* not JSON */ }
    return { status: r.status, body: parsed };
  } catch (e) { return { status: 0, body: String(e) }; }
};
const rowsOf = (b) => (Array.isArray(b) ? b
  : (b && ['items', 'bookmarks', 'results', 'data'].map((k) => b[k]).find(Array.isArray)) || []);
const tagsOf = (b) => {
  const t = b?.tags;
  if (Array.isArray(t)) return t.map((x) => (typeof x === 'string' ? x : x?.name ?? x?.tag ?? '')).map(String);
  if (typeof t === 'string') return t.split(',').map((s) => s.trim()).filter(Boolean);
  return [];
};

let exitCode = 0;
const browser = await chromium.launch();
try {
  let spec = null;
  for (let i = 0; i < 60 && !spec; i++) {
    const r = await api('GET', '/openapi.json');
    if (r.status === 200) spec = r.body; else await sleep(500);
    if (backend.exitCode !== null) break;
  }
  check(`the backend starts (${entry})`, Boolean(spec), spec ? `on :${PORT}` : backendLog.slice(-500));
  if (!spec) throw new Error('no backend');

  // The collection route, as a client would find it.
  const paths = Object.keys(spec.paths || {});
  const collection = paths.filter((p) => !p.includes('{') && spec.paths[p].get && spec.paths[p].post)
    .sort((a, b) => (b.toLowerCase().includes('bookmark') - a.toLowerCase().includes('bookmark')) || a.length - b.length)[0];
  check('the API declares a bookmarks collection', Boolean(collection), `${collection} of ${paths.join(' ')}`);
  if (!collection) throw new Error('no collection');
  const deref = (n) => (n?.$ref ? spec.components?.schemas?.[n.$ref.split('/').pop()] || {} : n || {});
  const createSchema = deref(spec.paths[collection].post.requestBody?.content?.['application/json']?.schema);
  const tagProp = deref(createSchema.properties?.tags);
  const tagsAreList = [tagProp.type, ...(tagProp.anyOf || []).map((a) => deref(a).type)].includes('array');
  const tagValue = (csv) => (tagsAreList ? csv.split(',').map((s) => s.trim()) : csv);

  // ── seed one bookmark through the API, then open the page ──────────────────
  const n = Date.now() % 100000;
  const SEED = { url: `https://example.com/seed-${n}`, title: `Seeded bookmark ${n}`, tags: tagValue('seedtag') };
  const seeded = await api('POST', collection, SEED);
  check('a bookmark seeded through the API is accepted', [200, 201].includes(seeded.status),
    `${seeded.status} ${JSON.stringify(seeded.body).slice(0, 160)}`);

  const page = await browser.newPage();
  const pageErrors = [];
  const consoleErrors = [];
  const failedCalls = [];
  const fromDisk = [];
  page.on('pageerror', (e) => pageErrors.push(String(e).slice(0, 200)));
  page.on('console', (m) => m.type() === 'error' && consoleErrors.push(m.text().slice(0, 200)));
  page.on('response', (r) => {
    if (r.status() >= 400 && r.request().resourceType() in { fetch: 1, xhr: 1 }) {
      failedCalls.push(`${r.request().method()} ${new URL(r.url()).pathname}${new URL(r.url()).search} -> ${r.status()}`);
    }
  });
  const byName = Object.fromEntries(htmlFiles.map((f) => [basename(f), f]));
  const pageDirs = [...new Set(htmlFiles.map((f) => join(f, '..')))];
  const TYPES = { '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css',
    '.svg': 'image/svg+xml', '.png': 'image/png', '.ico': 'image/x-icon', '.json': 'application/json' };
  for (const origin of intercepted) {
    await page.route(`${origin}/**`, async (route) => {
      const url = new URL(route.request().url());
      const upstream = BACKEND + url.pathname + url.search;
      let response;
      try { response = await route.fetch({ url: upstream, maxRedirects: 5 }); } catch (e) {
        return route.fulfill({ status: 502, body: `backend unreachable: ${e}` });
      }
      // A page the app does not serve: noted, then served from disk so the
      // rest of the page can still be judged. Its scripts and stylesheets
      // too: serving only the HTML left a page built by `app.js` empty, and
      // "the rest" was never judged at all (d2654660, 2026-09-28).
      const name = url.pathname === '/' ? 'index.html' : basename(url.pathname);
      if (response.status() === 404 && route.request().resourceType() === 'document' && byName[name]) {
        fromDisk.push(url.pathname);
        return route.fulfill({ status: 200, contentType: 'text/html', body: readFileSync(byName[name], 'utf8') });
      }
      if (response.status() === 404 && TYPES[extname(url.pathname)]) {
        const onDisk = pageDirs.map((d) => join(d, decodeURIComponent(url.pathname)))
          .find((f) => existsSync(f) && statSync(f).isFile());
        if (onDisk) {
          fromDisk.push(url.pathname);
          return route.fulfill({ status: 200, contentType: TYPES[extname(url.pathname)], body: readFileSync(onDisk) });
        }
      }
      return route.fulfill({ response });
    });
  }

  const shown = (title) => page.getByText(title, { exact: true }).filter({ visible: true });
  const settle = async () => { await page.waitForLoadState('networkidle').catch(() => {}); await sleep(600); };

  await page.goto(`${ORIGIN}/`, { waitUntil: 'networkidle' }).catch((e) => pageErrors.push(String(e)));
  await sleep(600);
  check(`the page is served by the app at ${ORIGIN}/`, !fromDisk.includes('/'),
    fromDisk.includes('/') ? 'the app answers 404; served from disk to judge the rest' : '');
  check('on first load, with no click, the seeded bookmark is listed', await shown(SEED.title).count() > 0,
    (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').slice(0, 160));
  const LIST_URL = page.url();

  // ── ADD through the form (on this page, or the page it links to) ──────────
  const findForm = async () => {
    for (const form of await page.locator('form').all()) {
      const hasUrl = await form.locator('input[type="url"], input[name*="url" i], input[id*="url" i], input[placeholder*="url" i]').count();
      if (hasUrl) return form;
    }
    return null;
  };
  let form = await findForm();
  if (!form) {
    const links = await page.locator('a[href]').evaluateAll((as) => as.map((a) => a.getAttribute('href')));
    const candidates = links.filter((h) => h && !/^(https?:|#|mailto:)/.test(h) && /\.html$|add|new|form|create/i.test(h));
    for (const href of [...candidates, ...Object.keys(byName).map((f) => `/${f}`)]) {
      await page.goto(new URL(href, ORIGIN).href, { waitUntil: 'networkidle' }).catch(() => {});
      form = await findForm();
      if (form) break;
    }
  }
  check('the page offers a form to add a bookmark', Boolean(form), form ? `at ${new URL(page.url()).pathname}` : 'no form with a url field');

  const ADD = { url: `https://example.com/added-${n}`, title: `Added through the form ${n}`, tags: 'formtag, extra' };
  if (form) {
    const fields = await form.locator('input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]), textarea').all();
    const filled = [];
    for (const field of fields) {
      const key = (await field.evaluate((el) => [el.name, el.id, el.placeholder, el.type,
        el.labels?.[0]?.innerText, el.closest('label')?.innerText].join(' '))).toLowerCase();
      let value = null;
      if (/tag/.test(key)) value = ADD.tags;
      else if (/url|link|href/.test(key)) value = ADD.url;
      else if (/title|name/.test(key)) value = ADD.title;
      else if (/desc|note/.test(key)) value = 'added by the row 2 hand-check';
      else if (await field.evaluate((el) => el.required)) value = 'x';
      if (value !== null) { await field.fill(value); filled.push(key.trim().split(/\s+/)[0] || '?'); }
    }
    console.log(`      filled: ${filled.join(', ')}`);
    const submit = form.locator('button[type="submit"], input[type="submit"], button:not([type])').first();
    if (await submit.count()) await submit.click().catch(() => form.evaluate((f) => f.requestSubmit()));
    else await form.evaluate((f) => f.requestSubmit());
    await settle();

    const stored = rowsOf((await api('GET', collection)).body).find((b) => b.url === ADD.url || b.url === `${ADD.url}/`);
    check('the bookmark added through the form is stored by the backend', Boolean(stored),
      failedCalls.length ? failedCalls.join(', ') : '');
    check('...with the tags typed into the form', stored && ['formtag', 'extra'].every((t) => tagsOf(stored).includes(t)),
      `stored tags ${JSON.stringify(stored?.tags)}`);
    await page.goto(LIST_URL, { waitUntil: 'networkidle' }).catch(() => {});
    await sleep(600);
    check('...and the list page shows it', await shown(ADD.title).count() > 0);
  }

  // ── FILTER by tag through the page's own control ──────────────────────────
  if (!(await shown(SEED.title).count())) {
    await page.goto(LIST_URL, { waitUntil: 'networkidle' }).catch(() => {});
    await sleep(600);
  }
  const tagControls = page.locator(
    'select, input[type="text"], input[type="search"], input:not([type])')
    .filter({ visible: true });
  let control = null;
  for (const c of await tagControls.all()) {
    const inForm = await c.evaluate((el) => Boolean(el.closest('form')?.querySelector('input[type="url"], input[name*="url" i], input[id*="url" i]')));
    const key = (await c.evaluate((el) => [el.name, el.id, el.placeholder, el.className,
      el.labels?.[0]?.innerText, el.closest('label')?.innerText].join(' '))).toLowerCase();
    if (!inForm && /tag|filter/.test(key)) { control = c; break; }
  }
  check('the list page has a control to filter by tag', Boolean(control));

  const applyFilter = async (tag) => {
    const kind = await control.evaluate((el) => el.tagName.toLowerCase());
    if (kind === 'select') {
      const readOptions = () => control.locator('option').evaluateAll((os) => os.map((o) => [o.value, o.textContent.trim()]));
      let options = await readOptions();
      let hit = options.find(([v, t]) => v === tag || t === tag || t.startsWith(`${tag} `));
      // A select rebuilt from the FILTERED list offers only the current tag;
      // a user goes back to "All" first, and so does this.
      const all = options.find(([v, t]) => v === '' || /^all/i.test(t));
      if (!hit && all) {
        await control.selectOption(all[0]);
        await settle();
        options = await readOptions();
        hit = options.find(([v, t]) => v === tag || t === tag || t.startsWith(`${tag} `));
      }
      if (!hit) return `the select offers ${JSON.stringify(options.map((o) => o[1]))}, not '${tag}'`;
      await control.selectOption(hit[0]);
    } else {
      await control.fill(tag);
      await control.press('Enter');
      const button = page.locator('button').filter({ hasText: /filter|apply|search|go/i }).filter({ visible: true }).first();
      if (await button.count()) await button.click().catch(() => {});
    }
    await settle();
    return '';
  };
  if (control) {
    const before = failedCalls.length;
    const missed = await applyFilter('seedtag');
    const seedShown = await shown(SEED.title).count() > 0;
    const addHidden = await shown(ADD.title).count() === 0;
    // "Hides" only counts beside a "keeps": a filter call that 500s hides
    // everything, and passed this check on d2654660 (2026-09-28).
    check("filtering by 'seedtag' keeps the bookmark that carries it", !missed && seedShown, missed);
    check('...and hides the one that does not', !missed && seedShown && addHidden,
      `${failedCalls.slice(before).join(', ')}`);
    const missed2 = await applyFilter('formtag');
    const addShown = await shown(ADD.title).count() > 0;
    check("filtering by 'formtag' shows the bookmark added through the form", !missed2 && addShown, missed2);
    check('...and hides the seeded one', !missed2 && addShown && await shown(SEED.title).count() === 0);
  }

  // ── reload: the list is the backend's, not the page's memory ──────────────
  await page.goto(LIST_URL, { waitUntil: 'networkidle' }).catch(() => {});
  await sleep(600);
  check('after a reload both bookmarks are listed',
    await shown(SEED.title).count() > 0 && await shown(ADD.title).count() > 0);

  check('no API call failed while using the page', failedCalls.length === 0, failedCalls.join(', '));
  check('no uncaught page error', pageErrors.length === 0, pageErrors.join(' | '));
  check('no console error', consoleErrors.length === 0, consoleErrors.join(' | ').slice(0, 300));
  if (fromDisk.length) console.log(`      served from disk because the app 404s them: ${[...new Set(fromDisk)].join(', ')}`);
} catch (e) {
  if (!['no backend', 'no collection'].includes(e.message)) check('the hand-check ran to the end', false, String(e).slice(0, 300));
} finally {
  await browser.close();
  backend.kill();
}
check('the backend logged no traceback', !backendLog.includes('Traceback'),
  backendLog.includes('Traceback') ? backendLog.slice(backendLog.indexOf('Traceback'), backendLog.indexOf('Traceback') + 400) : '');
const bad = results.filter((r) => !r.ok);
console.log(`\n${results.length - bad.length}/${results.length} page hand-checks passed`);
if (bad.length) exitCode = 1;
process.exit(exitCode);
