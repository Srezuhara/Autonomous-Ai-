/**
 * Where to go after signing in, taken from `?next=`.
 *
 * Only a path on THIS site: it must start with one slash. `//evil.example`
 * and `https://…` are absolute URLs to someone else's site, and a login page
 * that forwards to whatever `next` says is an open redirect — the classic way
 * to make a phishing link look like it came from us.
 */
export function safeNext(raw: string | null | undefined, fallback = '/dashboard'): string {
  if (!raw) return fallback;
  if (!raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/\\')) return fallback;
  return raw;
}
