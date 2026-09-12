/**
 * Who is signed in, for the whole app (Phase 28).
 *
 * `status` is three states, not a boolean, because "we have not asked yet" is
 * not "nobody is signed in": on a hard reload the access token is gone (it
 * lives in memory only) and the refresh cookie has to be traded for a new one
 * before anyone can say. A guard that treated "unknown" as "anonymous" would
 * bounce a signed-in user to /login on every reload.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { onSessionChange, refreshSession, getCurrentUser } from '../api/session';
import type { AuthUser } from '../api/session';
import { api } from '../api/client';
import { AuthContext } from './useAuth';
import type { AuthState } from './useAuth';

export function AuthProvider({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const [user, setUser] = useState<AuthUser | null>(getCurrentUser());
  const [checked, setChecked] = useState(getCurrentUser() !== null);

  useEffect(() => {
    const unsubscribe = onSessionChange(next => {
      setUser(prev => {
        // A different person (or nobody) now: nothing cached for the last one
        // may be shown to the next — their builds, their stats.
        if (prev?.id !== next?.id) queryClient.clear();
        return next;
      });
      setChecked(true);
    });
    if (!getCurrentUser()) {
      void refreshSession().finally(() => setChecked(true));
    }
    return unsubscribe;
  }, [queryClient]);

  const signOut = useCallback(async () => {
    await api.logout();
  }, []);

  const value = useMemo<AuthState>(() => ({
    status: !checked ? 'loading' : user ? 'authenticated' : 'anonymous',
    user,
    isAdmin: user?.role === 'admin',
    signOut,
  }), [checked, user, signOut]);

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/**
 * A fixed auth state, for tests and for rendering a page in isolation.
 * The app itself always uses <AuthProvider>.
 */
export function StaticAuthProvider({ value, children }: { value: Partial<AuthState>; children: ReactNode }) {
  const full: AuthState = {
    status: value.status ?? (value.user ? 'authenticated' : 'anonymous'),
    user: value.user ?? null,
    isAdmin: value.isAdmin ?? value.user?.role === 'admin',
    signOut: value.signOut ?? (async () => {}),
  };
  return <AuthContext.Provider value={full}>{children}</AuthContext.Provider>;
}
