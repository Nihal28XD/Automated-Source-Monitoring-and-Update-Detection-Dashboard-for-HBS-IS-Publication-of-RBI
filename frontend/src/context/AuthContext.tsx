import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { authApi } from '../api/auth';
import { setCsrfToken, setForbiddenHandler, setUnauthorizedHandler } from '../api/client';

export type AuthStatus = 'loading' | 'authenticated' | 'unauthenticated' | 'error';

export interface AuthUser {
  username: string;
  role: string;
  expiresAt: number | null;
}

interface AuthContextValue {
  status: AuthStatus;
  user: AuthUser | null;
  authRequired: boolean;
  sessionExpired: boolean;
  authError: string | null;
  forbiddenMessage: string | null;
  clearForbiddenMessage: () => void;
  login: (username: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  refreshSession: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export const AuthProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<AuthStatus>('loading');
  const [user, setUser] = useState<AuthUser | null>(null);
  const [authRequired, setAuthRequired] = useState<boolean>(true);
  const [sessionExpired, setSessionExpired] = useState<boolean>(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [forbiddenMessage, setForbiddenMessage] = useState<string | null>(null);
  const expiryTimerRef = useRef<number | null>(null);

  const clearExpiryTimer = useCallback(() => {
    if (expiryTimerRef.current !== null) {
      window.clearTimeout(expiryTimerRef.current);
      expiryTimerRef.current = null;
    }
  }, []);

  const markSessionExpired = useCallback(() => {
    clearExpiryTimer();
    setCsrfToken(null);
    setUser(null);
    setSessionExpired(true);
    setAuthRequired(true);
    setStatus('unauthenticated');
    queryClient.clear();
  }, [clearExpiryTimer, queryClient]);

  const scheduleExpiry = useCallback(
    (expiresAt: number | null | undefined) => {
      clearExpiryTimer();
      if (!expiresAt) return;
      const msUntilExpiry = expiresAt * 1000 - Date.now();
      if (msUntilExpiry <= 0) {
        markSessionExpired();
        return;
      }
      // Cap setTimeout delay to ~24 days (max 32-bit signed int ms)
      const clampedMs = Math.min(msUntilExpiry, 2147483647);
      expiryTimerRef.current = window.setTimeout(() => {
        markSessionExpired();
      }, clampedMs);
    },
    [clearExpiryTimer, markSessionExpired]
  );

  const refreshSession = useCallback(async () => {
    setAuthError(null);
    setStatus((prev) => (prev === 'authenticated' ? prev : 'loading'));
    try {
      const session = await authApi.getSession();
      const required = Boolean(session.auth_required);
      setAuthRequired(required);
      if (session.authenticated && session.username) {
        setUser({
          username: session.username,
          role: session.role || 'employee',
          expiresAt: session.expires_at ?? null,
        });
        setSessionExpired(false);
        setForbiddenMessage(null);
        setStatus('authenticated');
        scheduleExpiry(session.expires_at);
      } else if (!required) {
        clearExpiryTimer();
        setUser(null);
        setSessionExpired(false);
        setStatus('authenticated');
      } else {
        clearExpiryTimer();
        setUser(null);
        setStatus('unauthenticated');
      }
    } catch (err: any) {
      // Do NOT redirect to /login on /api/auth/session failure — prevents redirect loops
      clearExpiryTimer();
      setAuthError(err?.message || 'Unable to verify authentication session.');
      setStatus('error');
    }
  }, [clearExpiryTimer, scheduleExpiry]);

  useEffect(() => {
    refreshSession();
    return () => clearExpiryTimer();
  }, [refreshSession, clearExpiryTimer]);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      markSessionExpired();
    });
    setForbiddenHandler((message) => {
      setForbiddenMessage(message || 'Access denied.');
    });
    return () => {
      setUnauthorizedHandler(null);
      setForbiddenHandler(null);
    };
  }, [markSessionExpired]);

  const login = useCallback(
    async (username: string, password: string) => {
      const session = await authApi.login(username, password);
      setAuthRequired(Boolean(session.auth_required));
      setUser({
        username: session.username || username,
        role: session.role || 'employee',
        expiresAt: session.expires_at ?? null,
      });
      setSessionExpired(false);
      setAuthError(null);
      setForbiddenMessage(null);
      setStatus('authenticated');
      scheduleExpiry(session.expires_at);
    },
    [scheduleExpiry]
  );

  const logout = useCallback(async () => {
    clearExpiryTimer();
    try {
      await authApi.logout();
    } finally {
      setUser(null);
      setSessionExpired(false);
      setForbiddenMessage(null);
      queryClient.clear();
      setStatus(authRequired ? 'unauthenticated' : 'authenticated');
    }
  }, [authRequired, clearExpiryTimer, queryClient]);

  const clearForbiddenMessage = useCallback(() => setForbiddenMessage(null), []);

  return (
    <AuthContext.Provider
      value={{
        status,
        user,
        authRequired,
        sessionExpired,
        authError,
        forbiddenMessage,
        clearForbiddenMessage,
        login,
        logout,
        refreshSession,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return ctx;
}
