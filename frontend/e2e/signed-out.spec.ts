import { test, expect } from '@playwright/test';
import { ROUTES, PROTECTED_ROUTES } from './helpers';

/**
 * The guard chain, seen by a visitor with no session.
 *
 * Every other spec starts from the saved admin login, so this file clears it:
 * without that, a guard that stopped redirecting would pass every test in the
 * suite.
 */
test.use({ storageState: { cookies: [], origins: [] } });

test.describe('signed out', () => {
  for (const path of PROTECTED_ROUTES) {
    test(`${path} sends the visitor to Sign in, remembering where they were going`, async ({ page }) => {
      await page.goto(path);
      await page.waitForURL(/\/login\?/);
      await expect(page.getByRole('heading', { name: /welcome back/i }).first()).toBeVisible();
      expect(new URL(page.url()).searchParams.get('next')).toBe(path);
    });
  }

  test('the landing page loads and lists no builds', async ({ page }) => {
    await page.goto(ROUTES.landing);
    await page.waitForLoadState('networkidle');
    await expect(page).toHaveURL(/\/$/);
    // The builds feed is for a signed-in user's own builds only.
    await expect(page.locator('#builds')).toHaveCount(0);
  });

  test('the API refuses a request with no token', async ({ request }) => {
    for (const path of ['/projects/', '/stats', '/jobs/active']) {
      const res = await request.get(path, { failOnStatusCode: false });
      expect(res.status(), `GET ${path}`).toBe(401);
    }
  });
});
