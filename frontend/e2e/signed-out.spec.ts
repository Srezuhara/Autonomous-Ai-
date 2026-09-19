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

  // Phase 32: the gallery is public. A guard that swept it up with the other
  // routes would redirect here, and this is the test that would notice.
  test('/explore does NOT redirect a signed-out visitor', async ({ page }) => {
    await page.goto(ROUTES.explore);
    await page.waitForLoadState('networkidle');
    await expect(page).toHaveURL(/\/explore$/);
    await expect(page.getByRole('heading', { name: /explore/i }).first()).toBeVisible();
    await expect(page.getByRole('link', { name: 'Sign in' })).toBeVisible();
  });

  test('an unpublished or unknown project reads as not found, signed out', async ({ page }) => {
    await page.goto('/explore/0123456789abcdef0123456789abcdef');
    await expect(page.getByText(/not published, or never existed/)).toBeVisible();
    await expect(page).toHaveURL(/\/explore\//);
  });

  test('the gallery API answers with no token', async ({ request }) => {
    const res = await request.get('/gallery/');
    expect(res.status()).toBe(200);
    const body = await res.json();
    expect(typeof body.total).toBe('number');
  });

  test('the API refuses a request with no token', async ({ request }) => {
    for (const path of ['/projects/', '/stats', '/jobs/active']) {
      const res = await request.get(path, { failOnStatusCode: false });
      expect(res.status(), `GET ${path}`).toBe(401);
    }
  });
});
