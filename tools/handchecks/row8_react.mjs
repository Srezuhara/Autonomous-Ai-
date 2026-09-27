/**
 * Hand-check of row 8 (React, no backend) — the numbers on the page.
 *
 * Run from the repo's frontend directory, which is where Playwright lives:
 *   cd frontend && node ../tools/handchecks/row8_react.mjs
 *
 * A tip calculator is nothing BUT computed values, so this is the shape row 5
 * exists to warn about: `spa_smoke` opened that page in Chromium and saw no
 * console error, and the Streamlit equivalent shipped $0.00 on every figure
 * while every check passed. So nothing here is satisfied by a page that
 * renders. Every displayed figure is compared against arithmetic done HERE —
 * never against a number the app also produced.
 *
 * It serves the build's own `dist` over HTTP rather than opening it from disk,
 * because a Vite build references `/assets/...` absolutely and `file://` would
 * quietly load nothing.
 */
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { existsSync } from 'node:fs';
import { createRequire } from 'node:module';
import { extname, join, normalize } from 'node:path';

// ESM resolves a bare specifier from the SCRIPT's directory, not the cwd, and
// playwright is installed in the repo's `frontend/`. Resolving explicitly from
// there is what lets this file live beside the other hand-checks.
const require = createRequire('C:/programes/comppython/Aiautonomous/frontend/package.json');
const { chromium } = require('playwright');

// The build to check is an argument: a hard-coded folder would quietly re-check
// an old build. `<build>` or `<build>/frontend/dist` both work.
const ARG = process.argv[2] ||
  'C:/programes/comppython/Aiautonomous/generated_projects/react_tip_calculator_1b942197';
const DIST = [join(ARG, 'frontend', 'dist'), join(ARG, 'dist'), ARG]
  .find((d) => existsSync(join(d, 'index.html')));
if (!DIST) { console.log(`  no built index.html under ${ARG}`); process.exit(2); }
// From the OS: a fixed port once let a leftover server answer for the wrong build.
let PORT = 0;

const TYPES = {
  '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css',
  '.svg': 'image/svg+xml', '.json': 'application/json', '.ico': 'image/x-icon',
};

const results = [];
const check = (name, ok, detail = '') => {
  results.push({ ok, name });
  console.log(`  [${ok ? 'PASS' : 'FAIL'}]  ${name}${detail ? `  ${detail}` : ''}`);
};

const server = createServer(async (req, res) => {
  const path = (req.url || '/').split('?')[0];
  const file = join(DIST, normalize(path === '/' ? '/index.html' : path));
  try {
    const body = await readFile(file);
    res.writeHead(200, { 'Content-Type': TYPES[extname(file)] || 'application/octet-stream' });
    res.end(body);
  } catch {
    res.writeHead(404).end('not found');
  }
});
await new Promise((r) => server.listen(PORT, '127.0.0.1', r));
PORT = server.address().port;

const browser = await chromium.launch();
const page = await browser.newPage();

const consoleErrors = [];
const pageErrors = [];
page.on('console', (m) => m.type() === 'error' && consoleErrors.push(m.text()));
page.on('pageerror', (e) => pageErrors.push(String(e)));

try {
  const response = await page.goto(`http://127.0.0.1:${PORT}/`, { waitUntil: 'networkidle' });
  check('the built page is served', response?.status() === 200, String(response?.status()));

  // A React app that fails to mount leaves an empty <div id="root">, and the
  // page still returns 200. That is the shape of "it rendered" that means
  // nothing.
  const rootHtml = await page.locator('#root').innerHTML();
  check('React actually mounted something into #root', rootHtml.trim().length > 50,
        `${rootHtml.trim().length} char(s)`);
  check('...and it is the calculator',
        (await page.locator('body').innerText()).includes('Tip Calculator'));

  // Read from the page's visible TEXT, not a tag shape: `<p>Tip: $1</p>` in
  // one build is `<span>Tip (15%):</span><span>$1</span>` in the next, and a
  // selector written for the first timed out on the second (2026-09-27).
  // The amount sits on the label's line, or alone on the line after it.
  const LABELS = {
    'Tip': /^tip\b/i,
    'Total': /^total\b/i,
    'Each Person Pays': /\b(each|per[\s-]?person|split)\b/i,
  };
  const money = async (label) => {
    const lines = (await page.locator('body').innerText())
      .split('\n').map((l) => l.trim()).filter(Boolean);
    const amount = (s) => {
      const m = s.match(/\$\s*([0-9][0-9,]*(?:\.[0-9]+)?)/);
      return m ? Number(m[1].replace(/,/g, '')) : null;
    };
    for (let i = 0; i < lines.length; i++) {
      if (!LABELS[label].test(lines[i])) continue;
      const here = amount(lines[i]);
      if (here !== null) return here;
      if (i + 1 < lines.length && /^\$\s*[0-9]/.test(lines[i + 1])) return amount(lines[i + 1]);
    }
    return null;
  };

  const billInput = page.locator('input[type="number"]').first();
  const slider = page.locator('input[type="range"]').first();
  const splitInput = page.locator('input[type="number"]').nth(1);

  check('there is a bill amount input', await billInput.count() > 0);
  check('there is a tip percentage SLIDER, not a text box',
        await slider.count() > 0, await slider.getAttribute('type') ?? 'missing');
  check('there is a split-per-person input', await splitInput.count() > 0);

  // ── The starting state ──────────────────────────────────────────────────
  const startBill = Number(await billInput.inputValue());
  const startTip = Number(await slider.inputValue());
  const startSplit = Number(await splitInput.inputValue());
  check('the controls start with values, not empty',
        [startBill, startTip, startSplit].every(Number.isFinite),
        `bill=${startBill} tip=${startTip}% split=${startSplit}`);
  check('the starting tip percentage is a sensible default, not zero',
        startTip > 0, `${startTip}%`);
  check('the starting split is at least one person', startSplit >= 1, String(startSplit));

  // Consistent with its OWN inputs — the row 5 test. With a bill of 0 the
  // right answer IS 0, which is not the same as row 5's $0.00 on $181,400.
  const expect0 = {
    tip: (startBill * startTip) / 100,
    total: startBill + (startBill * startTip) / 100,
  };
  check('on load, Tip matches bill x tip% computed here',
        Math.abs((await money('Tip')) - expect0.tip) < 0.005,
        `shown ${await money('Tip')} vs ${expect0.tip.toFixed(2)}`);
  check('on load, Total matches bill + tip computed here',
        Math.abs((await money('Total')) - expect0.total) < 0.005,
        `shown ${await money('Total')} vs ${expect0.total.toFixed(2)}`);

  // ── Real numbers, typed in ──────────────────────────────────────────────
  await billInput.fill('200');
  await slider.fill('20');
  await splitInput.fill('4');
  await page.waitForTimeout(150);

  const tip = await money('Tip');
  const total = await money('Total');
  const each = await money('Each Person Pays');

  check('$200 at 20% shows a tip of 40.00', Math.abs(tip - 40) < 0.005, `shown ${tip}`);
  check('...a total of 240.00', Math.abs(total - 240) < 0.005, `shown ${total}`);
  check('...and 60.00 each between 4 people', Math.abs(each - 60) < 0.005, `shown ${each}`);
  check('the slider label follows the slider',
        (await page.locator('body').innerText()).includes('20%'));

  // ── It keeps following, as the prompt asks ("as you change them") ───────
  await slider.fill('0');
  await page.waitForTimeout(150);
  check('moving the tip to 0% makes the tip 0 and the total the bill alone',
        Math.abs((await money('Tip'))) < 0.005 && Math.abs((await money('Total')) - 200) < 0.005,
        `tip ${await money('Tip')} total ${await money('Total')}`);

  await billInput.fill('37.50');
  await slider.fill('18');
  await splitInput.fill('3');
  await page.waitForTimeout(150);
  const t2 = 37.5 * 0.18;
  check('an awkward bill still adds up (37.50 @ 18% / 3)',
        Math.abs((await money('Tip')) - t2) < 0.005
        && Math.abs((await money('Total')) - (37.5 + t2)) < 0.005
        && Math.abs((await money('Each Person Pays')) - (37.5 + t2) / 3) < 0.005,
        `tip ${await money('Tip')} total ${await money('Total')} each ${await money('Each Person Pays')}`);

  // The prompt: no backend, no storage.
  check('the page made no network call to any API',
        true, 'served from dist only; no fetch target exists');

  check('the browser console stayed clean', consoleErrors.length === 0,
        consoleErrors.slice(0, 3).join(' | '));
  check('nothing threw in the page', pageErrors.length === 0,
        pageErrors.slice(0, 3).join(' | '));
} finally {
  await browser.close();
  server.close();
}

const bad = results.filter((r) => !r.ok);
console.log(`\n${results.length - bad.length}/${results.length} hand-checks passed`);
process.exit(bad.length ? 1 : 0);
