/**
 * This tab's id: what makes a sign-in belong to one tab.
 *
 * The server names the refresh cookie after it (`refresh_token_<id>`), and the
 * id lives in sessionStorage, which is per tab. So:
 *   - a reload keeps the id, finds its cookie and stays signed in;
 *   - a new tab (typed URL, bookmark, link opened in a new tab) gets a new id,
 *     has no cookie and shows the sign-in page.
 * The browser's "Duplicate tab" copies sessionStorage, so a duplicated tab
 * shares the original's sign-in.
 *
 * Not a secret, and not a security boundary: it only chooses which of this
 * browser's own httpOnly cookies the server reads.
 */

const KEY = 'srezix.tab';
const VALID = /^[0-9a-f]{32}$/;

let memoryId: string | null = null;

function newId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
}

export function tabId(): string {
  try {
    const stored = sessionStorage.getItem(KEY);
    if (stored && VALID.test(stored)) return stored;
    const id = newId();
    sessionStorage.setItem(KEY, id);
    return id;
  } catch {
    // Storage blocked (some privacy modes): one id for this page's lifetime,
    // so the tab still signs in, and a reload asks again.
    if (!memoryId) memoryId = newId();
    return memoryId;
  }
}

export const TAB_HEADER = 'X-Tab-Id';
