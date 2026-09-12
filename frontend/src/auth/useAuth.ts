import { createContext, useContext } from 'react';
import type { AuthUser } from '../api/session';

export type AuthStatus = 'loading' | 'anonymous' | 'authenticated';

export interface AuthState {
  status: AuthStatus;
  user: AuthUser | null;
  isAdmin: boolean;
  signOut: () => Promise<void>;
}

/** Provided by <AuthProvider> (the app) or <StaticAuthProvider> (tests). */
export const AuthContext = createContext<AuthState | null>(null);

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth() must be used inside <AuthProvider>');
  }
  return ctx;
}
