import { Component, type ErrorInfo, type ReactNode } from 'react';

/**
 * The 500 page (Phase 35).
 *
 * Without it, an exception thrown while rendering any page unmounts the whole
 * tree and leaves a blank white screen: no sidebar, no message, no way out but
 * the address bar. It wraps the routed content only, so the navigation around
 * it survives, and `resetKey` (the pathname) clears it: moving to another page
 * is how a user recovers, and that must actually work.
 *
 * A class because React has no hook for this; `getDerivedStateFromError` is
 * only available to class components.
 */
type Props = { resetKey: string; children: ReactNode };
type State = { error: Error | null; key: string };

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, key: this.props.resetKey };

  static getDerivedStateFromError(error: Error): Partial<State> {
    return { error };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    return props.resetKey !== state.key ? { error: null, key: props.resetKey } : null;
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('Page crashed while rendering:', error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return (
      <div className="page-head" role="alert">
        <h1 className="page-head__title">Something went wrong</h1>
        <p className="page-head__sub">
          This page hit an error while loading. Your builds are unaffected: they
          run on the server, not in this tab.
        </p>
        <p>
          <button type="button" className="chip" onClick={() => window.location.reload()}>
            Reload the page
          </button>{' '}
          <a href="/" className="chip">Go to the home page</a>
        </p>
      </div>
    );
  }
}
