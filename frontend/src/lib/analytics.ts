import type { BeforeSendEvent } from '@vercel/analytics/react';

/**
 * Vercel Web Analytics: what leaves the browser.
 *
 * Only the path. Several pages carry personal data in the query string
 * (`/verify?email=…`, `/reset-password?email=…`, `/forgot-password?email=…`),
 * so the query and the fragment are dropped from every event before it is
 * sent. The path itself (`/projects/<id>`, `/explore/<id>`) names a build, not
 * a person.
 */
export function stripQuery(event: BeforeSendEvent): BeforeSendEvent | null {
  try {
    const url = new URL(event.url);
    url.search = '';
    url.hash = '';
    return { ...event, url: url.toString() };
  } catch {
    // An address we cannot parse could hold anything: send nothing.
    return null;
  }
}
