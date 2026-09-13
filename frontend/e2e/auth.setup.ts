import { test as setup, expect } from '@playwright/test';
import fs from 'node:fs';
import { AUTH_FILE, FIXTURE_BUILDS, authHeaders } from './helpers';

/**
 * Signs in once, as the admin, and saves the session for every page spec.
 *
 * Since Phase 28 every page but the landing redirects to Sign in, and the
 * access token lives only in memory — so what a spec needs is the refresh
 * cookie, which the app trades for a token on each load. Rotation does not
 * invalidate older copies (the server checks the JWT and `token_version`
 * only), so parallel workers can share this one file.
 *
 * Credentials: E2E_EMAIL / E2E_PASSWORD, else MATRIX_EMAIL / MATRIX_PASSWORD
 * from the environment or ../.env — the admin the live matrix already uses.
 * The sign-in goes through the UI on `localhost` (the baseURL), so the cookie
 * is issued for the same host the specs browse.
 */

function fromDotEnv(name: string): string | undefined {
  for (const file of ['../.env', '.env']) {
    if (!fs.existsSync(file)) continue;
    const m = fs.readFileSync(file, 'utf8').match(new RegExp(`^${name}=(.*)$`, 'm'));
    if (m) return m[1].trim().replace(/^["']|["']$/g, '');
  }
  return undefined;
}
const envOr = (...names: string[]) => names.map(n => process.env[n] ?? fromDotEnv(n)).find(Boolean);

setup('sign in as the E2E admin', async ({ page }) => {
  const email = envOr('E2E_EMAIL', 'MATRIX_EMAIL');
  const password = envOr('E2E_PASSWORD', 'MATRIX_PASSWORD');
  expect(email && password, 'set E2E_EMAIL / E2E_PASSWORD (or MATRIX_* in ../.env) to an admin account')
    .toBeTruthy();

  const health = await page.request.get('/health', { failOnStatusCode: false }).catch(() => null);
  expect(health?.ok(), 'the backend is not answering on :8000 — start it: '
    + 'venv/Scripts/python.exe start_server.py --no-reload --host 127.0.0.1').toBeTruthy();

  await page.goto('/dashboard');
  await page.waitForURL(/\/login/);
  // Routes animate out and then in; wait for the new screen, not just the URL.
  await page.getByRole('heading', { name: /welcome back/i }).first().waitFor();
  await page.getByLabel('Email', { exact: true }).fill(email!);
  await page.getByLabel('Password', { exact: true }).fill(password!);
  await page.getByRole('button', { name: /sign in/i }).click();
  await page.waitForURL(/\/dashboard$/);

  // Preconditions the specs rely on, stated here once rather than as a wall
  // of confusing failures later: an admin (integration asserts admin-only
  // routes), and the fixture builds (the layout/a11y/motion specs open them).
  const headers = await authHeaders(page.request);
  const me = await (await page.request.get('/auth/me', { headers })).json();
  expect(me.role, `${email} must be an admin (python -m api_platform.manage promote)`).toBe('admin');
  for (const [name, id] of Object.entries(FIXTURE_BUILDS)) {
    const res = await page.request.get(`/projects/${id}`, { headers, failOnStatusCode: false });
    expect(res.status(), `fixture build "${name}" (${id}) is missing or not the admin's`).toBe(200);
  }

  await page.context().storageState({ path: AUTH_FILE });
});
