/**
 * The signed-in session (Phase 28).
 *
 * Two tokens, deliberately held in two different places:
 *
 *   access  — short-lived (15 min). Kept in this module's memory ONLY: never
 *             localStorage, never a cookie page script can read. A reload
 *             loses it, which is fine, because…
 *   refresh — long-lived, an httpOnly cookie the browser sends to /auth and
 *             nothing else. No script, including ours, can read it. On load,
 *             and whenever the access token is rejected, one call to
 *             POST /auth/refresh turns it back into an access token.
 *             It is per TAB: named after this tab's id (see ./tab.ts), so a
 *             new tab starts signed out and a reload stays signed in.
 *
 * So an XSS bug can use a session while the page is open but cannot carry the
 * long-lived credential away.
 */

import { BASE_URL } from './base';
import { TAB_HEADER, tabId } from './tab';

/**
 * Phase 29: the Groq key gate. Every account brings its own key; `required`
 * is false for an admin, whose builds use the operator's pool. `ready` means a
 * saved key that passed its last check with Groq.
 */
export interface GroqKeyGate {
  required: boolean;
  ready: boolean;
  last4: string | null;
}

export interface AuthUser {
  id: string;
  email: string;
  display_name: string | null;
  role: 'user' | 'admin' | string;
  email_verified: boolean;
  created_at?: string;
  groq_key?: GroqKeyGate;
}

export interface AuthResponse {
  access_token: string;
  token_type: 'bearer';
  expires_in: number;
  user: AuthUser;
}

type Listener = (user: AuthUser | null) => void;

let accessToken: string | null = null;
let currentUser: AuthUser | null = null;
const listeners = new Set<Listener>();
let inflightRefresh: Promise<AuthResponse | null> | null = null;

export function getAccessToken(): string | null {
  return accessToken;
}

export function getCurrentUser(): AuthUser | null {
  return currentUser;
}

/** Store a fresh session (after login, verify, or refresh) and tell listeners. */
export function setSession(auth: AuthResponse | null): void {
  accessToken = auth?.access_token ?? null;
  currentUser = auth?.user ?? null;
  listeners.forEach(fn => fn(currentUser));
}

/**
 * The same person's details changed (a Groq key saved or removed): replace
 * them without touching the token. A no-op when nobody is signed in.
 */
export function updateCurrentUser(user: AuthUser): void {
  if (!accessToken) return;
  currentUser = user;
  listeners.forEach(fn => fn(currentUser));
}

/** Subscribe to sign-in / sign-out. Returns the unsubscribe function. */
export function onSessionChange(fn: Listener): () => void {
  listeners.add(fn);
  return () => { listeners.delete(fn); };
}

/**
 * Trade the refresh cookie for a new access token.
 *
 * Single-flight: a page that fires six requests at once and gets six 401s
 * makes ONE refresh call, not six — six would rotate the cookie six times and
 * five of the responses would carry a cookie the next one already replaced.
 *
 * `X-Requested-With` is required by the server on every cookie-authenticated
 * endpoint: a cross-site form cannot set a custom header, so the cookie can
 * never be spent by another origin.
 */
export function refreshSession(): Promise<AuthResponse | null> {
  if (inflightRefresh) return inflightRefresh;
  inflightRefresh = (async () => {
    try {
      const res = await fetch(`${BASE_URL}/auth/refresh`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'X-Requested-With': 'fetch', [TAB_HEADER]: tabId() },
      });
      if (!res.ok) {
        setSession(null);
        return null;
      }
      const auth = (await res.json()) as AuthResponse;
      setSession(auth);
      return auth;
    } catch {
      // Network failure is not a sign-out: keep whatever we had.
      return null;
    } finally {
      inflightRefresh = null;
    }
  })();
  return inflightRefresh;
}
