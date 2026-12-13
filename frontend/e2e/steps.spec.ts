import { test, expect, type Page } from '@playwright/test';

/**
 * The progress page's two step counters, on real saved builds (2026-12-13).
 *
 * A finished build read "9 of 9" in the pipeline header and "12 / 9" in the
 * Steps box: the header counted slots, the box counted events. Both now come
 * from `stepSummary` (src/lib/steps.ts). These builds cover each plan: a fresh
 * build that ran all twelve agents, a refine, a remix and a cancelled build.
 *
 * Set STEPS_SHOT_DIR to also save a screenshot of each page at each width.
 */

const BUILDS = {
  fresh12:   'bf441dbe-11ea-421f-998c-c85b6fa92fd9',  // the screenshot build
  refine:    'a62afd5f-156b-4614-a5bd-eb08deee647d',
  remix:     '94136446-5f40-44e7-bba2-7aebfc5564ac',
  cancelled: 'b7eddf83-c0b5-4b3d-8b9f-fdf630df5c7a',
  // The live check of 2026-12-13: Frontend Type Check skipped (hidden),
  // Remediation and Session Context ran, so it ends at 11 of 11.
  live11:    '447c4292-c773-44a7-9466-a235bf2adf26',
} as const;

const WIDTHS = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone',   width: 390,  height: 844 },
];

async function counters(page: Page) {
  const header = page.locator('.steptrack__count');
  // Generous: the dev server compiles the route on first visit.
  await expect(header).toContainText(/\d+\s*of\s*\d+/, { timeout: 30_000 });
  // The poll that brings the plan and history lands within a second or two.
  await page.waitForTimeout(1500);
  const h = (await header.textContent())!.match(/(\d+)\s*of\s*(\d+)/)!;
  const box = await page.locator('.bp-summary__count').textContent();
  const boxTotal = await page.locator('.bp-summary__row .figure__unit').first().textContent();
  const rows = await page.locator('.steptrack__list > li:not(.srow--terminal)').count();
  return {
    headerDone: Number(h[1]), headerTotal: Number(h[2]),
    boxDone: Number(box), boxTotal: Number(boxTotal!.replace(/[^\d]/g, '')),
    rows,
  };
}

for (const vp of WIDTHS) {
  for (const [name, id] of Object.entries(BUILDS)) {
    test(`${name} build: header and Steps box agree at ${vp.width}px`, async ({ page }) => {
      await page.setViewportSize({ width: vp.width, height: vp.height });
      await page.goto(`/build/${id}`);
      const c = await counters(page);

      expect(c.headerDone, 'finished count').toBe(c.boxDone);
      expect(c.headerTotal, 'total').toBe(c.boxTotal);
      expect(c.rows, 'one row per counted step').toBe(c.headerTotal);
      expect(c.headerDone, 'never more finished than total').toBeLessThanOrEqual(c.headerTotal);
      await expect(page.getByText('Frontend Generator')).toHaveCount(0);

      if (process.env.STEPS_SHOT_DIR) {
        await page.screenshot({
          path: `${process.env.STEPS_SHOT_DIR}/${name}-${vp.width}.png`, fullPage: true,
        });
      }
    });
  }
}

test('the screenshot build lists all twelve agents, by their new names', async ({ page }) => {
  await page.goto(`/build/${BUILDS.fresh12}`);
  const c = await counters(page);
  expect(c.headerTotal).toBe(12);
  await expect(page.getByText('Frontend Developer', { exact: true })).toBeVisible();
  await expect(page.getByText('Frontend Type Check', { exact: true })).toBeVisible();
  await expect(page.getByText('Tester', { exact: true })).toBeVisible();
  await expect(page.getByText('Documenter', { exact: true })).toBeVisible();
});

test.describe('a build that needed remediation, seen from India', () => {
  // The server stores naive UTC; the page used to print it as local time,
  // so a step that ran at 15:57 IST read 10:27.
  test.use({ timezoneId: 'Asia/Kolkata', locale: 'en-US' });

  test('rows say what happened, at the local time it happened', async ({ page }) => {
    await page.goto(`/build/${BUILDS.live11}`);
    const c = await counters(page);
    expect(c.headerTotal).toBe(11);
    await expect(page.getByText('Frontend Type Check', { exact: true })).toHaveCount(0);

    const remediation = page.locator('.srow', { hasText: 'Remediation' });
    await expect(remediation.locator('.srow__msg')).toContainText('2 files repaired · 2 passes');
    const ctx = page.locator('.srow', { hasText: 'Session Context' });
    await expect(ctx.locator('.srow__msg')).toHaveText('issues still open, see the handoff');

    const intent = page.locator('.srow', { hasText: 'Intent Analyzer' });
    await expect(intent.locator('.srow__time')).toHaveText(/03:57:02\s*PM/);
  });
});

test('the status pill shows no worker counter', async ({ page }) => {
  await page.goto(`/build/${BUILDS.fresh12}`);
  await expect(page.locator('.fstatus')).toContainText('Backend online');
  await expect(page.locator('.fstatus')).not.toContainText('active');
});

test('on a phone the status pill does not cover the end of the page', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(`/build/${BUILDS.fresh12}`);
  await counters(page);
  await page.evaluate(() => {
    // `instant`: the app sets smooth scrolling, and a measurement taken
    // mid-scroll reads the page as if it had not moved.
    const main = document.querySelector('.main-content') as HTMLElement;
    main.scrollTo({ top: main.scrollHeight, behavior: 'instant' });
    window.scrollTo({ top: document.body.scrollHeight, behavior: 'instant' });
  });
  await page.waitForTimeout(300);
  const r = await page.evaluate(() => {
    const slot = document.querySelector('.route-slot') as HTMLElement;
    const pill = (document.querySelector('.fstatus') as HTMLElement).getBoundingClientRect();
    const pad = parseFloat(getComputedStyle(slot).paddingBottom);
    return {
      contentBottom: slot.getBoundingClientRect().bottom - pad,
      pillTop: pill.top, pillLeft: pill.left, pillWidth: pill.width,
    };
  });
  expect(r.contentBottom, 'last content sits above the pill').toBeLessThanOrEqual(r.pillTop + 1);
  expect(r.pillWidth, 'the pill no longer spans the screen').toBeLessThan(390 / 2);
});
