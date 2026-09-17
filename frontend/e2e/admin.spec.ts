import { test, expect } from '@playwright/test';
import { authHeaders } from './helpers';

/**
 * The admin console, against the live backend (Phase 30).
 *
 * The saved session in `auth.setup.ts` is the E2E ADMIN, so these specs see the
 * console. What they are really checking is the part a unit test cannot: that
 * the real server's numbers reach the real page, and that the routes behind it
 * are genuinely admin-only rather than merely hidden.
 *
 * `/admin` is deliberately NOT in `PROTECTED_ROUTES`. Every route in that list
 * redirects a signed-out visitor to Sign in; this one must not — it renders the
 * 404 page, because a redirect would say "there is something here". That
 * difference is asserted below rather than being smoothed over by reusing the
 * list.
 */

test.describe('admin console', () => {
  test('the sidebar offers Admin to an admin, and the page loads', async ({ page }) => {
    await page.goto('/dashboard');
    const link = page.getByRole('link', { name: 'Admin' });
    await expect(link).toBeVisible();
    await link.click();
    await page.waitForURL(/\/admin$/);
    await expect(page.getByRole('heading', { name: 'Admin' })).toBeVisible();
  });

  test('builds come from the server with owners attached', async ({ page }) => {
    await page.goto('/admin');
    await expect(page.getByRole('tab', { name: /builds/i })).toBeVisible();
    // The live database has builds; the table must show at least one row and a
    // count taken from `total`, not from the page length.
    const rows = page.locator('.admin__table tbody tr');
    await expect(rows.first()).toBeVisible();
    await expect(page.locator('.admin__count')).toContainText(/\d+ builds?/);
  });

  test('integrity reports the record buckets the API actually returns',
    async ({ page, request }) => {
      const res = await request.get('/admin/integrity',
                                    { headers: await authHeaders(request) });
      expect(res.ok()).toBeTruthy();
      const body = await res.json();

      await page.goto('/admin');
      await page.getByRole('tab', { name: /integrity/i }).click();

      // The numbers on screen are the server's, not a recomputation.
      const card = (name: string) =>
        page.locator('.admin__card').filter({ hasText: name });
      await expect(card('No record')).toContainText(String(body.records.no_record));
      await expect(card('Unreadable')).toContainText(String(body.records.unreadable));

      // A record that cannot be parsed is flagged, not silently absorbed. The
      // live database has exactly one such build (9e0db56c, 2026-09-17), so
      // this asserts the real state rather than a fixture.
      if (body.records.unreadable > 0) {
        await expect(card('Unreadable')).toHaveClass(/admin__card--bad/);
      }
    });

  test('only checks that execute the artifact are labelled as such',
    async ({ page, request }) => {
      const res = await request.get('/admin/integrity',
                                    { headers: await authHeaders(request) });
      const body = await res.json();
      expect(body.executing_checks).toContain('static_smoke');

      await page.goto('/admin');
      await page.getByRole('tab', { name: /integrity/i }).click();

      for (const [check] of Object.entries(body.per_check).slice(0, 6)) {
        const row = page.locator('.admin__table tbody tr')
                        .filter({ hasText: check as string });
        if (!(await row.count())) continue;
        await expect(row.first()).toContainText(
          body.executing_checks.includes(check) ? 'executes' : 'static');
      }
    });

  test('the users view shows key state and no key material', async ({ page }) => {
    await page.goto('/admin');
    await page.getByRole('tab', { name: /users/i }).click();
    const table = page.locator('.admin__table');
    await expect(table).toBeVisible();
    await expect(table).toContainText(/ready|revoked|missing/);
    // A Groq key starts `gsk_`. Nothing resembling one may reach the page.
    await expect(page.locator('body')).not.toContainText(/gsk_[A-Za-z0-9]/);
  });
});

test.describe('admin routes are admin-only', () => {
  test.use({ storageState: { cookies: [], origins: [] } });

  test('an anonymous visitor gets the 404 page, NOT a redirect to sign in',
    async ({ page }) => {
      await page.goto('/admin');
      await page.waitForLoadState('networkidle');
      // The distinction that matters: a redirect confirms the route exists.
      expect(new URL(page.url()).pathname).toBe('/admin');
      await expect(page.getByRole('heading', { name: /not found/i })).toBeVisible();
    });

  test('every /admin API answers non-200 without a session', async ({ request }) => {
    for (const path of ['/admin/builds', '/admin/users', '/admin/integrity',
                        '/admin/health']) {
      const res = await request.get(path, { failOnStatusCode: false });
      expect(res.status(), `${path} answered ${res.status()} anonymously`)
        .not.toBe(200);
    }
  });
});
