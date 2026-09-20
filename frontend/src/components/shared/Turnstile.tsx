/**
 * Cloudflare Turnstile (Phase 33), on the two forms a script can abuse.
 *
 * **It renders nothing unless `VITE_TURNSTILE_SITE_KEY` is set.** A
 * self-hosted or development instance has no Cloudflare account, the server
 * does not ask for a token, and the form must not grow an empty box or wait
 * for a script that will never load. `useTurnstile` reports `configured:
 * false` in that case and the form submits exactly as it did before.
 *
 * The script is loaded once, lazily, by the first widget that needs it —
 * putting it in `index.html` would cost every visitor a third-party request
 * for a script two pages use.
 */
import { useEffect, useId, useRef, useState } from 'react';

const SITE_KEY = (import.meta.env?.VITE_TURNSTILE_SITE_KEY as string) ?? '';
const SCRIPT_SRC = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';

declare global {
  interface Window {
    turnstile?: {
      render: (el: HTMLElement, opts: Record<string, unknown>) => string;
      remove: (id: string) => void;
    };
  }
}

let scriptPromise: Promise<void> | null = null;

function loadScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  if (!scriptPromise) {
    scriptPromise = new Promise<void>((resolve, reject) => {
      const el = document.createElement('script');
      el.src = SCRIPT_SRC;
      el.async = true;
      el.onload = () => resolve();
      el.onerror = () => {
        scriptPromise = null;          // let a later mount try again
        reject(new Error('turnstile script failed to load'));
      };
      document.head.appendChild(el);
    });
  }
  return scriptPromise;
}

export interface TurnstileState {
  /** False when this deployment has no site key: no widget, no token needed. */
  configured: boolean;
  /** The solved token, or '' while unsolved. */
  token: string;
  setToken: (token: string) => void;
}

export function useTurnstile(): TurnstileState {
  const [token, setToken] = useState('');
  return { configured: !!SITE_KEY, token, setToken };
}

/**
 * Whether the form may be submitted. With Turnstile off this is always true —
 * the check must never be what stops a deployment that does not use it.
 */
export function turnstileReady(state: TurnstileState): boolean {
  return !state.configured || !!state.token;
}

export function TurnstileWidget({ state }: { state: TurnstileState }) {
  const holder = useRef<HTMLDivElement | null>(null);
  const [failed, setFailed] = useState(false);
  const id = useId();

  useEffect(() => {
    if (!state.configured || !holder.current) return;
    let widgetId: string | undefined;
    let cancelled = false;

    loadScript()
      .then(() => {
        if (cancelled || !holder.current || !window.turnstile) return;
        widgetId = window.turnstile.render(holder.current, {
          sitekey: SITE_KEY,
          callback: (t: string) => state.setToken(t),
          'expired-callback': () => state.setToken(''),
          'error-callback': () => state.setToken(''),
        });
      })
      .catch(() => { if (!cancelled) setFailed(true); });

    return () => {
      cancelled = true;
      if (widgetId && window.turnstile) {
        try { window.turnstile.remove(widgetId); } catch { /* already gone */ }
      }
    };
    // `state.setToken` is a stable setter; re-rendering on every token change
    // would tear the widget down mid-challenge.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.configured]);

  if (!state.configured) return null;
  if (failed) {
    return (
      <p className="auth-alert auth-alert--error turnstile-failed" role="alert">
        The human check could not be loaded. Check your connection or any
        content blocker, then reload the page.
      </p>
    );
  }
  return <div ref={holder} id={`turnstile-${id}`} className="turnstile-widget" />;
}
